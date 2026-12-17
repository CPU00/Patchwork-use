"""Unified quota and USD budget controller across all four cloud model tiers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading
from typing import Any, Literal

from ..core.cost_guard import CostGuard

TierName = Literal["free", "paid"]


@dataclass(frozen=True, slots=True)
class ModelQuotaPolicy:
    """Per-model free-tier RPD quota and paid-tier per-1M token pricing."""

    model: str
    free_rpd_limit: int | None
    input_usd_per_1m: float = 0.0
    output_usd_per_1m: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "free_rpd_limit": self.free_rpd_limit,
            "input_usd_per_1m": self.input_usd_per_1m,
            "output_usd_per_1m": self.output_usd_per_1m,
        }


@dataclass(frozen=True, slots=True)
class BudgetAuthorization:
    """Decision returned before invoking a cloud model call."""

    allowed: bool
    recommended_tier: TierName
    reason: str = ""
    session_usd: float = 0.0
    daily_usd: float = 0.0
    free_rpd_used: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "recommended_tier": self.recommended_tier,
            "reason": self.reason,
            "session_usd": self.session_usd,
            "daily_usd": self.daily_usd,
            "free_rpd_used": self.free_rpd_used,
        }


DEFAULT_MODEL_QUOTA_POLICIES: dict[str, ModelQuotaPolicy] = {
    "gemini-decision-2": ModelQuotaPolicy(
        model="gemini-decision-2",
        free_rpd_limit=10_000,
        input_usd_per_1m=0.15,
        output_usd_per_1m=0.60,
    ),
    "gemini-4-live": ModelQuotaPolicy(
        model="gemini-4-live",
        free_rpd_limit=None,
        input_usd_per_1m=0.50,
        output_usd_per_1m=2.00,
    ),
    "gemini-embedding-2": ModelQuotaPolicy(
        model="gemini-embedding-2",
        free_rpd_limit=1_000,
        input_usd_per_1m=0.02,
        output_usd_per_1m=0.0,
    ),
    "gemini-robotics-er-2-preview": ModelQuotaPolicy(
        model="gemini-robotics-er-2-preview",
        free_rpd_limit=20,
        input_usd_per_1m=0.30,
        output_usd_per_1m=1.20,
    ),
    "gemini-4-hydrogen": ModelQuotaPolicy(
        model="gemini-4-hydrogen",
        free_rpd_limit=20,
        input_usd_per_1m=0.35,
        output_usd_per_1m=1.40,
    ),
    "gemini-2.5-flash": ModelQuotaPolicy(
        model="gemini-2.5-flash",
        free_rpd_limit=250,
        input_usd_per_1m=0.15,
        output_usd_per_1m=0.60,
    ),
}


class BudgetController:
    """Enforces per-model free-tier RPD quotas, auto paid fallback, and USD hard caps."""

    def __init__(
        self,
        cost_guard: CostGuard | None = None,
        policies: dict[str, ModelQuotaPolicy] | None = None,
        ledger_path: Path | None = None,
    ) -> None:
        self.cost_guard: CostGuard = cost_guard if cost_guard is not None else CostGuard()
        merged: dict[str, ModelQuotaPolicy] = dict(DEFAULT_MODEL_QUOTA_POLICIES)
        if policies:
            merged.update(policies)
        self.policies: dict[str, ModelQuotaPolicy] = merged
        self.ledger_path: Path | None = Path(ledger_path) if ledger_path is not None else None
        self._lock = threading.RLock()
        self._today: str = self._today_key()
        self._free_rpd_used: dict[str, int] = {}
        self._paid_calls: dict[str, int] = {}
        self._paid_usd_by_model: dict[str, float] = {}
        self._tokens_by_model: dict[str, dict[str, int]] = {}
        self._extra_session_usd: float = 0.0
        self._prior_ledger_daily_usd: float = 0.0
        self._load_ledger()

    @staticmethod
    def _today_key() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _rollover_if_new_day(self) -> None:
        today = self._today_key()
        if today != self._today:
            self._today = today
            self._free_rpd_used.clear()
            self._paid_calls.clear()
            self._paid_usd_by_model.clear()
            self._prior_ledger_daily_usd = 0.0

    def _load_ledger(self) -> None:
        if self.ledger_path is None or not self.ledger_path.is_file():
            return
        try:
            raw = json.loads(self.ledger_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        if not isinstance(raw, dict):
            return
        day_entry = raw.get(self._today)
        if not isinstance(day_entry, dict):
            return
        free_map = day_entry.get("free_rpd_used")
        if isinstance(free_map, dict):
            self._free_rpd_used = {str(k): int(v) for k, v in free_map.items()}
        paid_calls = day_entry.get("paid_calls")
        if isinstance(paid_calls, dict):
            self._paid_calls = {str(k): int(v) for k, v in paid_calls.items()}
        paid_usd = day_entry.get("paid_usd_by_model")
        if isinstance(paid_usd, dict):
            self._paid_usd_by_model = {str(k): float(v) for k, v in paid_usd.items()}
        self._prior_ledger_daily_usd = float(day_entry.get("total_paid_usd", 0.0))

    def _persist_ledger(self) -> None:
        if self.ledger_path is None:
            return
        data: dict[str, Any] = {}
        if self.ledger_path.is_file():
            try:
                loaded = json.loads(self.ledger_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, ValueError, TypeError):
                data = {}
        data[self._today] = {
            "free_rpd_used": dict(self._free_rpd_used),
            "paid_calls": dict(self._paid_calls),
            "paid_usd_by_model": {k: round(v, 6) for k, v in self._paid_usd_by_model.items()},
            "total_paid_usd": round(self._prior_ledger_daily_usd + self._extra_session_usd, 6),
        }
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.ledger_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.ledger_path)

    @property
    def session_usd(self) -> float:
        return self.cost_guard.session_usd + self._extra_session_usd

    @property
    def daily_usd(self) -> float:
        return self.cost_guard.daily_usd + self._extra_session_usd + self._prior_ledger_daily_usd

    def _check_paid_cap(
        self,
        *,
        estimated_usd: float,
        free_used: int,
    ) -> BudgetAuthorization | None:
        cur_session = self.session_usd
        cur_daily = self.daily_usd
        max_session = self.cost_guard.cfg.max_session_usd
        max_daily = self.cost_guard.cfg.max_daily_usd
        est = max(0.0, float(estimated_usd))

        if cur_session >= max_session or (est > 0.0 and cur_session + est > max_session):
            return BudgetAuthorization(
                allowed=False,
                recommended_tier="paid",
                reason=(
                    f"Session USD hard cap reached "
                    f"(${cur_session:.4f} + ${est:.4f} vs cap ${max_session:.2f})"
                ),
                session_usd=round(cur_session, 6),
                daily_usd=round(cur_daily, 6),
                free_rpd_used=free_used,
            )
        if cur_daily >= max_daily or (est > 0.0 and cur_daily + est > max_daily):
            return BudgetAuthorization(
                allowed=False,
                recommended_tier="paid",
                reason=(
                    f"Daily USD hard cap reached "
                    f"(${cur_daily:.4f} + ${est:.4f} vs cap ${max_daily:.2f})"
                ),
                session_usd=round(cur_session, 6),
                daily_usd=round(cur_daily, 6),
                free_rpd_used=free_used,
            )
        return None

    def authorize_call(
        self,
        model: str,
        *,
        preferred_tier: TierName = "free",
        estimated_usd: float = 0.0,
    ) -> BudgetAuthorization:
        """Authorize a cloud model call, switching free -> paid when RPD is exhausted."""
        with self._lock:
            self._rollover_if_new_day()
            policy = self.policies.get(model)
            free_used = self._free_rpd_used.get(model, 0)
            cur_session = self.session_usd
            cur_daily = self.daily_usd

            if preferred_tier == "free":
                free_limit = policy.free_rpd_limit if policy is not None else None
                if free_limit is None or free_used < free_limit:
                    return BudgetAuthorization(
                        allowed=True,
                        recommended_tier="free",
                        reason="within_free_rpd",
                        session_usd=round(cur_session, 6),
                        daily_usd=round(cur_daily, 6),
                        free_rpd_used=free_used,
                    )
                blocked = self._check_paid_cap(estimated_usd=estimated_usd, free_used=free_used)
                if blocked is not None:
                    return blocked
                return BudgetAuthorization(
                    allowed=True,
                    recommended_tier="paid",
                    reason=f"free_rpd_exhausted ({free_used}/{free_limit}); fallback_to_paid",
                    session_usd=round(cur_session, 6),
                    daily_usd=round(cur_daily, 6),
                    free_rpd_used=free_used,
                )

            blocked = self._check_paid_cap(estimated_usd=estimated_usd, free_used=free_used)
            if blocked is not None:
                return blocked
            return BudgetAuthorization(
                allowed=True,
                recommended_tier="paid",
                reason="paid_authorized",
                session_usd=round(cur_session, 6),
                daily_usd=round(cur_daily, 6),
                free_rpd_used=free_used,
            )

    def record_usage(
        self,
        model: str,
        *,
        tier_used: TierName,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float | None = None,
    ) -> dict[str, Any]:
        """Record completed call usage against free RPD or paid USD budgets."""
        in_tok = max(0, int(input_tokens))
        out_tok = max(0, int(output_tokens))
        with self._lock:
            self._rollover_if_new_day()
            tok_bucket = self._tokens_by_model.setdefault(
                model, {"input_tokens": 0, "output_tokens": 0}
            )
            tok_bucket["input_tokens"] += in_tok
            tok_bucket["output_tokens"] += out_tok

            if tier_used == "free":
                self._free_rpd_used[model] = self._free_rpd_used.get(model, 0) + 1
                actual_cost = 0.0
            else:
                self._paid_calls[model] = self._paid_calls.get(model, 0) + 1
                if cost_usd is not None:
                    actual_cost = max(0.0, float(cost_usd))
                else:
                    policy = self.policies.get(model)
                    if policy is not None:
                        actual_cost = (
                            in_tok * policy.input_usd_per_1m + out_tok * policy.output_usd_per_1m
                        ) / 1_000_000.0
                    else:
                        actual_cost = 0.0
                self._extra_session_usd += actual_cost
                self._paid_usd_by_model[model] = (
                    self._paid_usd_by_model.get(model, 0.0) + actual_cost
                )

            self._persist_ledger()
            return {
                "model": model,
                "tier_used": tier_used,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "cost_usd": round(actual_cost, 6),
                "free_rpd_used": self._free_rpd_used.get(model, 0),
                "session_usd": round(self.session_usd, 6),
                "daily_usd": round(self.daily_usd, 6),
            }

    def summary(self) -> dict[str, Any]:
        """Return a structured summary of current quotas, spend, and caps."""
        with self._lock:
            self._rollover_if_new_day()
            return {
                "date": self._today,
                "session_usd": round(self.session_usd, 6),
                "daily_usd": round(self.daily_usd, 6),
                "max_session_usd": self.cost_guard.cfg.max_session_usd,
                "max_daily_usd": self.cost_guard.cfg.max_daily_usd,
                "free_rpd_used": dict(self._free_rpd_used),
                "paid_calls": dict(self._paid_calls),
                "paid_usd_by_model": {k: round(v, 6) for k, v in self._paid_usd_by_model.items()},
                "tokens_by_model": {k: dict(v) for k, v in self._tokens_by_model.items()},
                "policies": {k: v.to_dict() for k, v in self.policies.items()},
            }


__all__ = [
    "BudgetAuthorization",
    "BudgetController",
    "DEFAULT_MODEL_QUOTA_POLICIES",
    "ModelQuotaPolicy",
    "TierName",
]
