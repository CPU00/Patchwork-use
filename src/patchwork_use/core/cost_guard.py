"""Real-time USD token metering, daily budget caps, and click-stagnation breaker."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import tempfile
from typing import Any

from .config import CostBudgetConfig


class BudgetExceededError(RuntimeError):
    """Raised when a session or daily USD budget cap is breached."""


class StagnationDetectedError(RuntimeError):
    """Raised when repeated clicks in the same region produce no visual change."""


def _serialize_modality_details(details: Any) -> list[dict[str, Any]]:
    if not details:
        return []
    out: list[dict[str, Any]] = []
    for item in details:
        out.append(
            {
                "modality": str(getattr(item, "modality", "") or ""),
                "token_count": int(getattr(item, "token_count", 0) or 0),
            }
        )
    return out


def extract_usage_fields(usage: Any) -> dict[str, Any]:
    """Extract all diagnostic ``usage_metadata`` fields from a Live API message."""
    if usage is None:
        return {}
    return {
        "prompt_token_count": int(getattr(usage, "prompt_token_count", 0) or 0),
        "response_token_count": int(getattr(usage, "response_token_count", 0) or 0),
        "thoughts_token_count": int(getattr(usage, "thoughts_token_count", 0) or 0),
        "total_token_count": int(getattr(usage, "total_token_count", 0) or 0),
        "prompt_tokens_details": _serialize_modality_details(
            getattr(usage, "prompt_tokens_details", None)
        ),
        "response_tokens_details": _serialize_modality_details(
            getattr(usage, "response_tokens_details", None)
        ),
        "tool_use_prompt_tokens_details": _serialize_modality_details(
            getattr(usage, "tool_use_prompt_tokens_details", None)
        ),
        "cache_tokens_details": _serialize_modality_details(
            getattr(usage, "cache_tokens_details", None)
        ),
    }


@dataclass(slots=True)
class TokenLedger:
    """Cumulative token counters for a single live session."""

    input_text: int = 0
    input_image: int = 0
    input_audio: int = 0
    output_text: int = 0
    output_audio: int = 0

    def total_usd(self, cfg: CostBudgetConfig) -> float:
        return (
            self.input_text * cfg.input_text_usd_per_1m
            + self.input_image * cfg.input_image_usd_per_1m
            + self.input_audio * cfg.input_audio_usd_per_1m
            + self.output_text * cfg.output_text_usd_per_1m
            + self.output_audio * cfg.output_audio_usd_per_1m
        ) / 1_000_000.0

    def to_dict(self, cfg: CostBudgetConfig) -> dict[str, Any]:
        return {
            "input_text": self.input_text,
            "input_image": self.input_image,
            "input_audio": self.input_audio,
            "output_text": self.output_text,
            "output_audio": self.output_audio,
            "session_usd": round(self.total_usd(cfg), 6),
        }


@dataclass(slots=True)
class _ClickSample:
    x_px: float
    y_px: float
    mad: float


@dataclass(slots=True)
class CostGuard:
    """Enforces session/daily USD limits and repeated-click stagnation stops."""

    cfg: CostBudgetConfig = field(default_factory=CostBudgetConfig)
    daily_ledger_path: Path = field(
        default_factory=lambda: Path(tempfile.gettempdir()) / "patchwork_use_spend.json"
    )
    ledger: TokenLedger = field(default_factory=TokenLedger)
    usage_events: list[dict[str, Any]] = field(default_factory=list)
    _prior_daily_usd: float = field(default=0.0, init=False)
    _recent_clicks: list[_ClickSample] = field(default_factory=list, init=False)
    _prev_cum_tokens: tuple[int, int, int, int, int] = field(default=(0, 0, 0, 0, 0), init=False)

    def __post_init__(self) -> None:
        self._prior_daily_usd = self._load_today_spend()

    @staticmethod
    def _today_key() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _load_today_spend(self) -> float:
        if not self.daily_ledger_path.is_file():
            return 0.0
        try:
            raw = json.loads(self.daily_ledger_path.read_text(encoding="utf-8"))
            return float(raw.get(self._today_key(), 0.0))
        except (OSError, ValueError, TypeError):
            return 0.0

    def persist_daily_spend(self) -> None:
        today = self._today_key()
        data: dict[str, float] = {}
        if self.daily_ledger_path.is_file():
            try:
                loaded = json.loads(self.daily_ledger_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = {str(k): float(v) for k, v in loaded.items()}
            except (OSError, ValueError, TypeError):
                data = {}
        data[today] = round(self.daily_usd, 6)
        self.daily_ledger_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.daily_ledger_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.daily_ledger_path)

    @property
    def session_usd(self) -> float:
        return self.ledger.total_usd(self.cfg)

    @property
    def daily_usd(self) -> float:
        return self._prior_daily_usd + self.session_usd

    def reset_connection_usage_baseline(self) -> None:
        """Reset cumulative baseline after a fresh WebSocket connection."""
        self._prev_cum_tokens = (0, 0, 0, 0, 0)

    def record_tokens(
        self,
        *,
        input_text: int = 0,
        input_image: int = 0,
        input_audio: int = 0,
        output_text: int = 0,
        output_audio: int = 0,
    ) -> float:
        self.ledger.input_text += max(0, int(input_text))
        self.ledger.input_image += max(0, int(input_image))
        self.ledger.input_audio += max(0, int(input_audio))
        self.ledger.output_text += max(0, int(output_text))
        self.ledger.output_audio += max(0, int(output_audio))
        self.check_budget()
        return self.session_usd

    def record_usage_metadata(self, usage: Any) -> float:
        """Consume a ``google.genai.types.UsageMetadata`` object into the ledger."""
        if usage is None:
            return self.session_usd

        snapshot = extract_usage_fields(usage)
        self.usage_events.append(snapshot)
        if len(self.usage_events) > 200:
            self.usage_events = self.usage_events[-200:]

        def _extract_modalities(details: Any) -> tuple[int, int, int]:
            text_t = image_t = audio_t = 0
            if not details:
                return 0, 0, 0
            for item in details:
                mod = str(getattr(item, "modality", "") or "").upper()
                cnt = int(getattr(item, "token_count", 0) or 0)
                if "AUDIO" in mod:
                    audio_t += cnt
                elif "IMAGE" in mod or "VIDEO" in mod:
                    image_t += cnt
                else:
                    text_t += cnt
            return text_t, image_t, audio_t

        in_t, in_img, in_aud = _extract_modalities(
            getattr(usage, "prompt_tokens_details", None)
        )
        tool_t, tool_img, tool_aud = _extract_modalities(
            getattr(usage, "tool_use_prompt_tokens_details", None)
        )
        in_t += tool_t
        in_img += tool_img
        in_aud += tool_aud

        out_t_det, _, out_aud = _extract_modalities(
            getattr(usage, "response_tokens_details", None)
        )
        thoughts = int(getattr(usage, "thoughts_token_count", 0) or 0)
        prompt_total = int(getattr(usage, "prompt_token_count", 0) or 0)
        resp_total = int(getattr(usage, "response_token_count", 0) or 0)

        if prompt_total > (in_t + in_img + in_aud):
            in_t += prompt_total - (in_t + in_img + in_aud)
        out_t = out_t_det + thoughts
        if resp_total > (out_t_det + out_aud):
            out_t += resp_total - (out_t_det + out_aud)

        if self.cfg.usage_is_cumulative:
            p_in_t, p_in_img, p_in_aud, p_out_t, p_out_aud = self._prev_cum_tokens
            d_in_t = max(0, in_t - p_in_t) if in_t >= p_in_t else in_t
            d_in_img = max(0, in_img - p_in_img) if in_img >= p_in_img else in_img
            d_in_aud = max(0, in_aud - p_in_aud) if in_aud >= p_in_aud else in_aud
            d_out_t = max(0, out_t - p_out_t) if out_t >= p_out_t else out_t
            d_out_aud = max(0, out_aud - p_out_aud) if out_aud >= p_out_aud else out_aud
            self._prev_cum_tokens = (in_t, in_img, in_aud, out_t, out_aud)
            in_t, in_img, in_aud, out_t, out_aud = d_in_t, d_in_img, d_in_aud, d_out_t, d_out_aud

        return self.record_tokens(
            input_text=in_t,
            input_image=in_img,
            input_audio=in_aud,
            output_text=out_t,
            output_audio=out_aud,
        )

    def check_budget(self) -> None:
        if self.session_usd >= self.cfg.max_session_usd:
            raise BudgetExceededError(
                f"Session spend ${self.session_usd:.4f} reached cap ${self.cfg.max_session_usd:.2f}"
            )
        if self.daily_usd >= self.cfg.max_daily_usd:
            raise BudgetExceededError(
                f"Daily spend ${self.daily_usd:.4f} reached cap ${self.cfg.max_daily_usd:.2f}"
            )

    def record_click(self, x_px: float, y_px: float, mad_after_click: float) -> None:
        """Detect stuck UI loops when repeated clicks yield no frame delta."""
        self._recent_clicks.append(_ClickSample(x_px=x_px, y_px=y_px, mad=mad_after_click))
        limit = self.cfg.stagnation_repeat_clicks
        if len(self._recent_clicks) > limit:
            self._recent_clicks = self._recent_clicks[-limit:]
        if len(self._recent_clicks) < limit:
            return
        anchor = self._recent_clicks[0]
        all_near = all(
            math.hypot(s.x_px - anchor.x_px, s.y_px - anchor.y_px) <= self.cfg.stagnation_radius_px
            for s in self._recent_clicks
        )
        all_static = all(s.mad < self.cfg.stagnation_mad_threshold for s in self._recent_clicks)
        if all_near and all_static:
            raise StagnationDetectedError(
                f"Stagnation detected: {limit} clicks near ({anchor.x_px:.0f},{anchor.y_px:.0f}) "
                f"with MAD < {self.cfg.stagnation_mad_threshold}"
            )

    def summary(self) -> dict[str, Any]:
        out = self.ledger.to_dict(self.cfg)
        out["daily_usd"] = round(self.daily_usd, 6)
        out["max_session_usd"] = self.cfg.max_session_usd
        out["max_daily_usd"] = self.cfg.max_daily_usd
        out["usage_events_count"] = len(self.usage_events)
        out["usage_is_cumulative"] = self.cfg.usage_is_cumulative
        return out


__all__ = [
    "BudgetExceededError",
    "CostGuard",
    "StagnationDetectedError",
    "TokenLedger",
    "extract_usage_fields",
]
