"""Zero-dependency Anthropic Messages API provider."""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import time
from typing import Any
import urllib.error
import urllib.request

from PIL import Image

from .base import (
    ModelCapability,
    ProviderRequest,
    ProviderResponse,
    ProviderTier,
)

ANTHROPIC_CAPABILITIES: frozenset[ModelCapability] = frozenset(
    {
        ModelCapability.FAST_CLASSIFICATION,
        ModelCapability.UI_GROUNDING,
        ModelCapability.LONG_HORIZON_PLANNING,
        ModelCapability.SKILL_GENERATION,
    }
)

AnthropicTransport = Callable[
    [str, dict[str, str], dict[str, Any], float],
    tuple[int, dict[str, Any]],
]


def _encode_image_b64_jpeg(image: Any) -> str:
    if isinstance(image, bytes):
        return base64.b64encode(image).decode("ascii")
    if isinstance(image, Path):
        if image.suffix.lower() in (".jpg", ".jpeg"):
            return base64.b64encode(image.read_bytes()).decode("ascii")
        with Image.open(image) as opened:
            buf = io.BytesIO()
            opened.convert("RGB").save(buf, format="JPEG", quality=85)
            return base64.b64encode(buf.getvalue()).decode("ascii")
    if isinstance(image, Image.Image):
        buf = io.BytesIO()
        image.convert("RGB").save(buf, format="JPEG", quality=85)
        return base64.b64encode(buf.getvalue()).decode("ascii")
    raise TypeError(f"Unsupported image input type: {type(image).__name__}")


def _default_anthropic_transport(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout_s: float,
) -> tuple[int, dict[str, Any]]:
    raw_body = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url=url, data=raw_body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = int(getattr(resp, "status", 200))
            payload = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(payload) if payload.strip() else {}
            return status, parsed if isinstance(parsed, dict) else {"raw": parsed}
    except urllib.error.HTTPError as exc:
        err_text = ""
        try:
            err_text = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            err_text = str(exc)
        try:
            parsed_err = json.loads(err_text)
            if isinstance(parsed_err, dict):
                return int(exc.code), parsed_err
        except ValueError:
            pass
        return int(exc.code), {"error": {"message": err_text or str(exc)}}


@dataclass(slots=True)
class AnthropicConfig:
    """Configuration for Anthropic Messages API inference."""

    name: str = "anthropic"
    model: str = "claude-sonnet-4-20250514"
    api_key: str = ""
    base_url: str = "https://api.anthropic.com/v1"
    anthropic_version: str = "2023-06-01"
    max_tokens: int = 2048
    timeout_s: float = 30.0
    tier: ProviderTier = "paid"
    estimated_cost_per_call_usd: float = 0.005
    capabilities: frozenset[ModelCapability] = ANTHROPIC_CAPABILITIES


class AnthropicProvider:
    """Stdlib ``urllib.request`` client for Anthropic Messages API."""

    def __init__(
        self,
        config: AnthropicConfig | None = None,
        *,
        transport: AnthropicTransport | None = None,
    ) -> None:
        self.config: AnthropicConfig = config if config is not None else AnthropicConfig()
        self.name: str = self.config.name
        self.model: str = self.config.model
        self.is_local: bool = False
        self.tier: ProviderTier = self.config.tier
        self._transport: AnthropicTransport = (
            transport if transport is not None else _default_anthropic_transport
        )
        self._custom_transport = transport is not None

    def supported_capabilities(self) -> frozenset[ModelCapability]:
        return self.config.capabilities

    def estimated_cost_usd(self, req: ProviderRequest) -> float:
        del req
        return max(0.0, float(self.config.estimated_cost_per_call_usd))

    def _resolved_api_key(self) -> str:
        if self.config.api_key:
            return self.config.api_key
        return os.environ.get("ANTHROPIC_API_KEY", "").strip()

    def is_available(self) -> bool:
        if self._custom_transport:
            return True
        return bool(self._resolved_api_key())

    def invoke(self, req: ProviderRequest) -> ProviderResponse:
        if req.capability not in self.config.capabilities:
            return ProviderResponse(
                ok=False,
                provider=self.name,
                model=self.config.model,
                tier_used=self.tier,
                error=f"unsupported_capability: {req.capability.value}",
            )

        t0 = time.perf_counter()
        url = f"{self.config.base_url.rstrip('/')}/messages"
        headers: dict[str, str] = {
            "content-type": "application/json",
            "x-api-key": self._resolved_api_key(),
            "anthropic-version": self.config.anthropic_version,
        }

        content_blocks: list[dict[str, Any]] = []
        if req.image is not None:
            b64 = _encode_image_b64_jpeg(req.image)
            content_blocks.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/jpeg",
                        "data": b64,
                    },
                }
            )
        content_blocks.append({"type": "text", "text": req.prompt or "Analyze the input."})

        body: dict[str, Any] = {
            "model": self.config.model,
            "max_tokens": int(req.payload.get("max_tokens", self.config.max_tokens)),
            "messages": [{"role": "user", "content": content_blocks}],
        }
        system_prompt = req.payload.get("system_prompt")
        if isinstance(system_prompt, str) and system_prompt.strip():
            body["system"] = system_prompt.strip()

        timeout_s = min(self.config.timeout_s, max(1.0, req.deadline_ms / 1000.0))

        try:
            status, payload = self._transport(url, headers, body, timeout_s)
        except Exception as exc:  # noqa: BLE001
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return ProviderResponse(
                ok=False,
                provider=self.name,
                model=self.config.model,
                tier_used=self.tier,
                latency_ms=round(elapsed_ms, 2),
                error=f"{type(exc).__name__}: {exc}",
            )

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if status >= 400:
            err_obj = payload.get("error", payload)
            if isinstance(err_obj, dict):
                msg = str(err_obj.get("message", err_obj))
            else:
                msg = str(err_obj)
            return ProviderResponse(
                ok=False,
                provider=self.name,
                model=self.config.model,
                tier_used=self.tier,
                latency_ms=round(elapsed_ms, 2),
                error=f"HTTP {status}: {msg}",
            )

        blocks = payload.get("content")
        text_parts: list[str] = []
        if isinstance(blocks, list):
            for blk in blocks:
                if isinstance(blk, dict) and blk.get("type") == "text":
                    text_parts.append(str(blk.get("text", "")))
        text = "\n".join(part for part in text_parts if part)

        usage = payload.get("usage")
        usage_dict = dict(usage) if isinstance(usage, dict) else {}

        return ProviderResponse(
            ok=True,
            provider=self.name,
            model=str(payload.get("model", self.config.model)),
            tier_used=self.tier,
            latency_ms=round(elapsed_ms, 2),
            cost_usd=self.estimated_cost_usd(req),
            data={"raw": payload, "usage": usage_dict},
            text=text,
            error="",
        )


__all__ = [
    "ANTHROPIC_CAPABILITIES",
    "AnthropicConfig",
    "AnthropicProvider",
    "AnthropicTransport",
]
