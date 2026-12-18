"""Layer-4 Multi-Tier Grounding Bridge for ``patchwork-pack-game``.

Enforces the Patchwork-Use multi-tier grounding ladder:
  Tier 0: ``LearnedAnchorCache`` ($0, <5 ms deterministic visual/UIA/OCR replay)
  Tier 1-4a: UIA / Template / OCR / SoM box lookup via ``AutoCoordinateResolver``
  Tier 4b: ``SoMGridGrounder`` (discrete choice via Decision 2 / Live 4 before scarce VLMs)
  Tier 5a: Optional ``CapabilityRouter`` pool
  Tier 5b: Optional ``RoboticsER2Client`` fallback (strictly budget-capped per session)
  Tier 6a: Optional local VLM (``DeixisLocalClient``)
  Tier 6b: Explicit ``fallback_norm`` direct coordinates
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
import threading
import time
from typing import TYPE_CHECKING, Any

from PIL import Image

from patchwork_use.core.coords import localized_roi_mad
from patchwork_use.core.distiller import LearnedAnchorCache
from patchwork_use.core.grounding import (
    AutoCoordinateResolver,
    DeixisLocalClient,
    RoboticsER2Client,
    SomBoxLike,
    clamp_norm,
)
from patchwork_use.core.som_grid_grounder import (
    ChoiceSelectorFn,
    SoMGridGrounder,
    make_decision2_choice_selector,
    make_live_choice_selector,
)

if TYPE_CHECKING:
    from patchwork_use.providers.router import CapabilityRouter


def _default_anchor_dir() -> Path:
    return Path.home() / ".cache" / "patchwork-pack-game" / "anchors"


@dataclass(slots=True)
class GameGroundingConfig:
    """Configuration for the Layer-4 multi-tier game grounding bridge."""

    anchor_dir: Path | None = None
    prefer_som_grid_before_scarce_vlm: bool = True
    auto_promote_anchor: bool = True
    enable_local_vlm: bool = False
    min_confirm_mad: float = 1.0
    scarce_vlm_budget_per_session: int = 10


class GameGroundingBridge:
    """Multi-tier Layer-4 grounding bridge backed by ``AutoCoordinateResolver``."""

    def __init__(
        self,
        config: GameGroundingConfig | None = None,
        *,
        anchor_cache: LearnedAnchorCache | None = None,
        decision_engine: Any | None = None,
        live_session: Any | None = None,
        som_grid_grounder: SoMGridGrounder | None = None,
        capability_router: CapabilityRouter | None = None,
        robotics_client: RoboticsER2Client | None = None,
        deixis_client: DeixisLocalClient | None = None,
        uia_provider: Callable[[str], tuple[int, int] | None] | None = None,
        template_provider: Callable[[Image.Image, str], tuple[int, int] | None] | None = None,
        ocr_provider: Callable[[Image.Image, str], tuple[int, int] | None] | None = None,
        grid_rows: int = 4,
        grid_cols: int = 4,
        zoom_passes: int = 2,
    ) -> None:
        self.config: GameGroundingConfig = (
            config if config is not None else GameGroundingConfig()
        )
        self._lock = threading.Lock()
        self._scarce_vlm_calls_used: int = 0

        if anchor_cache is not None:
            self.anchor_cache: LearnedAnchorCache = anchor_cache
        else:
            store_dir = (
                self.config.anchor_dir
                if self.config.anchor_dir is not None
                else _default_anchor_dir()
            )
            self.anchor_cache = LearnedAnchorCache(store_dir)

        if som_grid_grounder is not None:
            self.som_grid_grounder: SoMGridGrounder = som_grid_grounder
        else:
            decision_selector: ChoiceSelectorFn | None = None
            live_selector: ChoiceSelectorFn | None = None
            if decision_engine is not None:
                decision_selector = make_decision2_choice_selector(decision_engine)
            elif capability_router is not None:
                decision_selector = make_decision2_choice_selector(capability_router)
            if live_session is not None:
                live_selector = make_live_choice_selector(live_session)
            self.som_grid_grounder = SoMGridGrounder(
                decision_selector=decision_selector,
                live_selector=live_selector,
                grid_rows=grid_rows,
                grid_cols=grid_cols,
                zoom_passes=zoom_passes,
            )

        self.capability_router: CapabilityRouter | None = capability_router
        self.robotics_client: RoboticsER2Client | None = robotics_client
        if deixis_client is not None:
            self.deixis_client: DeixisLocalClient | None = deixis_client
        elif self.config.enable_local_vlm:
            self.deixis_client = DeixisLocalClient()
        else:
            self.deixis_client = None

        self.resolver: AutoCoordinateResolver = AutoCoordinateResolver(
            anchor_cache=self.anchor_cache,
            uia_provider=uia_provider,
            template_provider=template_provider,
            ocr_provider=ocr_provider,
            som_grid_grounder=self.som_grid_grounder,
            capability_router=self.capability_router,
            prefer_som_grid_before_scarce_vlm=self.config.prefer_som_grid_before_scarce_vlm,
            robotics_client=self.robotics_client,
            deixis_client=self.deixis_client,
            enable_deixis=self.config.enable_local_vlm,
            auto_promote_anchor=False,
        )

    @property
    def scarce_vlm_calls_used(self) -> int:
        """Number of scarce VLM (Robotics-ER 2) calls consumed in this session."""
        return self._scarce_vlm_calls_used

    def locate(
        self,
        image: Image.Image,
        target_key: str,
        target_desc: str,
        *,
        som_boxes: Sequence[SomBoxLike] | None = None,
        fallback_norm: tuple[int, int] | None = None,
        allow_cloud: bool = True,
    ) -> dict[str, Any]:
        """Locate ``target_key`` / ``target_desc`` using the multi-tier grounding cascade."""
        t0 = time.perf_counter()

        # Tier 0: Fast local LearnedAnchorCache lookup ($0, <5 ms)
        if target_key.strip():
            anchor = self.anchor_cache.lookup(target_key, image)
            if anchor is not None:
                return {
                    "ok": True,
                    "x_norm": clamp_norm(anchor.x_norm),
                    "y_norm": clamp_norm(anchor.y_norm),
                    "tier": "anchor_cache",
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "promoted": False,
                    "reason": f"anchor_cache:{anchor.target_key}",
                    "scarce_vlm_calls_used": self._scarce_vlm_calls_used,
                }

        eff_desc = target_desc.strip() or target_key.strip()

        with self._lock:
            orig_robotics = self.resolver.robotics_client
            orig_router = self.resolver.capability_router
            orig_som_grid = self.resolver.som_grid_grounder
            try:
                if not allow_cloud:
                    self.resolver.robotics_client = None
                    self.resolver.capability_router = None
                    self.resolver.som_grid_grounder = None
                elif self._scarce_vlm_calls_used >= self.config.scarce_vlm_budget_per_session:
                    self.resolver.robotics_client = None

                res = self.resolver.resolve(
                    image=image,
                    target_desc=eff_desc,
                    som_boxes=som_boxes,
                )
                if res.tier in ("robotics_er2", "robotics_er2_zoom"):
                    self._scarce_vlm_calls_used += 1
            finally:
                self.resolver.robotics_client = orig_robotics
                self.resolver.capability_router = orig_router
                self.resolver.som_grid_grounder = orig_som_grid

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        if res.ok and res.x_norm is not None and res.y_norm is not None:
            return {
                "ok": True,
                "x_norm": int(res.x_norm),
                "y_norm": int(res.y_norm),
                "tier": res.tier,
                "latency_ms": elapsed_ms,
                "promoted": False,
                "reason": res.reason,
                "scarce_vlm_calls_used": self._scarce_vlm_calls_used,
            }

        if fallback_norm is not None:
            fx = clamp_norm(fallback_norm[0])
            fy = clamp_norm(fallback_norm[1])
            return {
                "ok": True,
                "x_norm": fx,
                "y_norm": fy,
                "tier": "direct",
                "latency_ms": elapsed_ms,
                "promoted": False,
                "reason": "fallback_norm",
                "scarce_vlm_calls_used": self._scarce_vlm_calls_used,
            }

        return {
            "ok": False,
            "x_norm": None,
            "y_norm": None,
            "tier": res.tier,
            "latency_ms": elapsed_ms,
            "promoted": False,
            "reason": res.reason or "no_grounding_match",
            "scarce_vlm_calls_used": self._scarce_vlm_calls_used,
        }

    def confirm_and_promote(
        self,
        target_key: str,
        before_img: Image.Image,
        after_img: Image.Image,
        x_norm: int,
        y_norm: int,
        *,
        target_desc: str = "",
        verified_by_state: bool = False,
    ) -> bool:
        """Promote ``target_key`` into ``LearnedAnchorCache`` if post-action visual/state change is confirmed."""
        if not target_key.strip():
            return False
        mad = localized_roi_mad(before_img, after_img, x_norm, y_norm)
        if verified_by_state or mad >= self.config.min_confirm_mad:
            self.anchor_cache.promote(
                target_key,
                before_img,
                clamp_norm(x_norm),
                clamp_norm(y_norm),
                ocr_text=target_desc.strip(),
            )
            return True
        return False

    def enforce_multitier_ladder(self) -> dict[str, Any]:
        """Verify that the bridge enforces the multi-tier ladder instead of bare scarce VLM calls."""
        has_auto_resolver = isinstance(self.resolver, AutoCoordinateResolver)
        has_som_grid_grounder = self.resolver.som_grid_grounder is not None
        prefer_som_grid = self.resolver.prefer_som_grid_before_scarce_vlm is True
        ok = has_auto_resolver and has_som_grid_grounder and prefer_som_grid
        return {
            "ok": ok,
            "has_auto_resolver": has_auto_resolver,
            "has_som_grid_grounder": has_som_grid_grounder,
            "som_grid_available": bool(
                self.resolver.som_grid_grounder is not None
                and self.resolver.som_grid_grounder.is_available()
            ),
            "prefer_som_grid_before_scarce_vlm": prefer_som_grid,
            "has_anchor_cache": self.anchor_cache is not None,
            "has_capability_router": self.capability_router is not None,
            "has_robotics_fallback": self.robotics_client is not None,
            "has_local_vlm": bool(
                self.deixis_client is not None and self.config.enable_local_vlm
            ),
            "scarce_vlm_budget_per_session": self.config.scarce_vlm_budget_per_session,
            "scarce_vlm_calls_used": self._scarce_vlm_calls_used,
        }


__all__ = [
    "GameGroundingBridge",
    "GameGroundingConfig",
]
