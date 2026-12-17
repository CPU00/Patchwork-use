"""Zero-dependency OpenAI-compatible provider (OpenAI, OpenRouter, vLLM, Ollama, llama.cpp)."""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass, field
import io
import json
import os
from pathlib import Path
import time
from typing import Any
import urllib.error
import urllib.request

from PIL import Image

from ..core.grounding import parse_vlm_grounding_output
from .base import (
    ModelCapability,
    ProviderRequest,
    ProviderResponse,
    ProviderTier,
)

DEFAULT_OPENAI_COMPAT_CAPABILITIES: frozenset[ModelCapability] = frozenset(
    {
        ModelCapability.FAST_CLASSIFICATION,
        ModelCapability.UI_GROUNDING,
        ModelCapability.LONG_HORIZON_PLANNING,
        ModelCapability.SKILL_GENERATION,
        ModelCapability.EMBEDDING,
    }
)

HttpJsonTransport = Callable[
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


def _default_urllib_transport(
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
class OpenAICompatConfig:
    """Configuration for any OpenAI-compatible local or cloud inference endpoint."""

    name: str = "openai_compat"
    base_url: str = "http://127.0.0.1:18089/v1"
    model: str = "qwen2.5-vl"
    api_key: str = ""
    is_local: bool = True
    tier: ProviderTier | None = None
    timeout_s: float = 30.0
    extra_headers: dict[str, str] = field(default_factory=dict)
    capabilities: frozenset[ModelCapability] = DEFAULT_OPENAI_COMPAT_CAPABILITIES
    estimated_cost_per_call_usd: float = 0.0


class OpenAICompatProvider:
    """Stdlib ``urllib.request`` client for OpenAI, OpenRouter, vLLM, Ollama, and llama.cpp."""

    def __init__(
        self,
        config: OpenAICompatConfig | None = None,
        *,
        transport: HttpJsonTransport | None = None,
    ) -> None:
        self.config: OpenAICompatConfig = config if config is not None else OpenAICompatConfig()
        self.name: str = self.config.name
        self.model: str = self.config.model
        self.is_local: bool = self.config.is_local
        if self.config.tier is not None:
            self.tier: ProviderTier = self.config.tier
        else:
            self.tier = "local" if self.config.is_local else "paid"
        self._transport: HttpJsonTransport = (
            transport if transport is not None else _default_urllib_transport
        )
        self._custom_transport = transport is not None

    def supported_capabilities(self) -> frozenset[ModelCapability]:
        return self.config.capabilities

    def estimated_cost_usd(self, req: ProviderRequest) -> float:
        del req
        if self.is_local or self.tier == "local":
            return 0.0
        return max(0.0, float(self.config.estimated_cost_per_call_usd))

    def _resolved_api_key(self) -> str:
        if self.config.api_key:
            return self.config.api_key
        if not self.is_local:
            return os.environ.get("OPENAI_API_KEY", "").strip()
        return ""

    def is_available(self) -> bool:
        if self._custom_transport:
            return True
        if self.is_local:
            return bool(self.config.base_url.strip())
        return bool(self.config.base_url.strip() and self._resolved_api_key())

    def _build_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        api_key = self._resolved_api_key()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        headers.update(self.config.extra_headers)
        return headers

    def _build_chat_body(self, req: ProviderRequest) -> dict[str, Any]:
        messages: list[dict[str, Any]] = []
        system_prompt = req.payload.get("system_prompt")
        if isinstance(system_prompt, str) and system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt.strip()})

        if req.image is not None:
            b64 = _encode_image_b64_jpeg(req.image)
            content_parts: list[dict[str, Any]] = [
                {"type": "text", "text": req.prompt or "Describe the image."},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                },
            ]
            messages.append({"role": "user", "content": content_parts})
        else:
            messages.append({"role": "user", "content": req.prompt})

        body: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
        }
        if "temperature" in req.payload:
            body["temperature"] = float(req.payload["temperature"])
        if "max_tokens" in req.payload:
            body["max_tokens"] = int(req.payload["max_tokens"])
        return body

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
        base = self.config.base_url.rstrip("/")
        headers = self._build_headers()
        timeout_s = min(self.config.timeout_s, max(1.0, req.deadline_ms / 1000.0))

        if req.capability == ModelCapability.EMBEDDING:
            url = f"{base}/embeddings"
            body: dict[str, Any] = {
                "model": self.config.model,
                "input": req.prompt or str(req.payload.get("input", "")),
            }
        else:
            url = f"{base}/chat/completions"
            body = self._build_chat_body(req)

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

        usage = payload.get("usage")
        usage_dict = dict(usage) if isinstance(usage, dict) else {}
        cost_usd = self.estimated_cost_usd(req)

        if req.capability == ModelCapability.EMBEDDING:
            items = payload.get("data")
            vec: list[float] = []
            if isinstance(items, list) and items and isinstance(items[0], dict):
                raw_vec = items[0].get("embedding")
                if isinstance(raw_vec, list):
                    vec = [float(x) for x in raw_vec]
            return ProviderResponse(
                ok=bool(vec),
                provider=self.name,
                model=str(payload.get("model", self.config.model)),
                tier_used=self.tier,
                latency_ms=round(elapsed_ms, 2),
                cost_usd=cost_usd if vec else 0.0,
                data={"embedding": vec, "dim": len(vec), "usage": usage_dict},
                text="",
                error="" if vec else "empty_embedding_response",
            )

        choices = payload.get("choices")
        text = ""
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            msg_obj = choices[0].get("message")
            if isinstance(msg_obj, dict):
                raw_content = msg_obj.get("content", "")
                if isinstance(raw_content, str):
                    text = raw_content
                elif isinstance(raw_content, list):
                    parts = [
                        str(p.get("text", ""))
                        for p in raw_content
                        if isinstance(p, dict) and p.get("type") == "text"
                    ]
                    text = "\n".join(p for p in parts if p)

        resp_data: dict[str, Any] = {"raw": payload, "usage": usage_dict}
        if req.capability == ModelCapability.UI_GROUNDING:
            raw_size = req.payload.get("image_size")
            parsed_size: tuple[int, int] | None = None
            if isinstance(raw_size, (list, tuple)) and len(raw_size) == 2:
                try:
                    parsed_size = (int(raw_size[0]), int(raw_size[1]))
                except (TypeError, ValueError):
                    parsed_size = None
            elif isinstance(req.image, Image.Image):
                parsed_size = req.image.size
            parsed = parse_vlm_grounding_output(
                text,
                image_size=parsed_size,
                latency_ms=elapsed_ms,
                tier="capability_router",
            )
            resp_data["x_norm"] = parsed.x_norm
            resp_data["y_norm"] = parsed.y_norm
            resp_data["not_found"] = parsed.not_found
            resp_data["grounding_ok"] = parsed.ok
            resp_data["grounding_reason"] = parsed.reason

        return ProviderResponse(
            ok=True,
            provider=self.name,
            model=str(payload.get("model", self.config.model)),
            tier_used=self.tier,
            latency_ms=round(elapsed_ms, 2),
            cost_usd=cost_usd,
            data=resp_data,
            text=text,
            error="",
        )


__all__ = [
    "DEFAULT_OPENAI_COMPAT_CAPABILITIES",
    "HttpJsonTransport",
    "OpenAICompatConfig",
    "OpenAICompatProvider",
]
