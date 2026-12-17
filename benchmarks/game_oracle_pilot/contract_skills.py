"""Contract-based skill library with persistent failure memory and NCC drift self-healing.

Models each game UI skill with explicit ``preconditions``, ``actions``,
``postconditions``, ``recovery``, ``failure_modes``, ``game_build``, and
``validation_stats``. Uses ``patchwork_use.core.distiller.match_patch_ncc``
for deterministic pixel replay and 1-step visual re-localization under UI drift.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import time
from typing import Any

from PIL import Image

from patchwork_use import GatewayDecision, PatchworkRuntime
from patchwork_use.core.distiller import compute_image_phash, match_patch_ncc

from .client import VIEWPORT_HEIGHT, VIEWPORT_WIDTH, BlackBoxPlayerView


@dataclass(slots=True)
class ContractSkill:
    """Declarative contract-backed UI skill persisted across episodes."""

    skill_id: str
    button_id: str
    label_text: str
    capability_name: str = "game.click_screen"
    game_build: str = "v1.0"
    preconditions: list[str] = field(default_factory=list)
    actions: list[dict[str, Any]] = field(default_factory=list)
    postconditions: list[str] = field(default_factory=list)
    recovery: dict[str, str] = field(default_factory=dict)
    failure_modes: dict[str, dict[str, Any]] = field(default_factory=dict)
    validation_stats: dict[str, Any] = field(
        default_factory=lambda: {
            "attempts": 0,
            "hits": 0,
            "localized_replays": 0,
            "drift_heals": 0,
            "last_ncc_score": 0.0,
            "last_healed_build": "",
        }
    )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ContractSkill:
        return cls(
            skill_id=str(data["skill_id"]),
            button_id=str(data["button_id"]),
            label_text=str(data["label_text"]),
            capability_name=str(data.get("capability_name", "game.click_screen")),
            game_build=str(data.get("game_build", "v1.0")),
            preconditions=[str(x) for x in data.get("preconditions", [])],
            actions=[dict(a) for a in data.get("actions", [])],
            postconditions=[str(x) for x in data.get("postconditions", [])],
            recovery={str(k): str(v) for k, v in dict(data.get("recovery", {})).items()},
            failure_modes={str(k): dict(v) for k, v in dict(data.get("failure_modes", {})).items()},
            validation_stats=dict(data.get("validation_stats", {})),
        )


@dataclass(slots=True)
class FailureEpisodeRecord:
    """Persistent memory entry summarizing an observed failure mode."""

    key: str
    skill_id: str
    code: str
    ui_state: str
    classification: str
    recommended_recovery: str
    count: int = 1
    verified_benign_gate: bool = False
    last_seen_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class FailureMemoryStore:
    """JSON-backed failure-episode memory persisted inside a temporary run store."""

    def __init__(self, store_dir: Path | str) -> None:
        self.store_dir = Path(store_dir)
        self.path = self.store_dir / "failure_memory.json"
        self._records: dict[str, FailureEpisodeRecord] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for key, item in raw.items():
                if isinstance(item, dict):
                    self._records[str(key)] = FailureEpisodeRecord(**item)

    def _save(self) -> None:
        self.store_dir.mkdir(parents=True, exist_ok=True)
        payload = {k: v.to_dict() for k, v in sorted(self._records.items())}
        self.path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    def get(self, skill_id: str, code: str) -> FailureEpisodeRecord | None:
        return self._records.get(f"{skill_id}:{code}")

    def record(
        self,
        skill_id: str,
        code: str,
        ui_state: str,
        *,
        classification: str,
        recommended_recovery: str,
        verified_benign_gate: bool = False,
    ) -> FailureEpisodeRecord:
        key = f"{skill_id}:{code}"
        now_ms = int(time.time() * 1000)
        existing = self._records.get(key)
        if existing is None:
            rec = FailureEpisodeRecord(
                key=key,
                skill_id=skill_id,
                code=code,
                ui_state=ui_state,
                classification=classification,
                recommended_recovery=recommended_recovery,
                count=1,
                verified_benign_gate=verified_benign_gate,
                last_seen_ms=now_ms,
            )
            self._records[key] = rec
        else:
            existing.count += 1
            existing.ui_state = ui_state
            existing.classification = classification
            existing.recommended_recovery = recommended_recovery
            existing.verified_benign_gate = existing.verified_benign_gate or verified_benign_gate
            existing.last_seen_ms = now_ms
            rec = existing
        self._save()
        return rec

    def all_records(self) -> dict[str, dict[str, Any]]:
        return {k: v.to_dict() for k, v in sorted(self._records.items())}


def default_arena_contracts() -> dict[str, ContractSkill]:
    """Return baseline contract definitions before visual patches are distilled."""
    return {
        "complete_prereq": ContractSkill(
            skill_id="complete_prereq",
            button_id="complete_prereq",
            label_text="Complete Prereq",
            preconditions=["logged_in"],
            postconditions=["quest_prereq_done==True", "ui_state==OK"],
            recovery={"UI_DRIFT": "ncc_full_frame_relocalize"},
            failure_modes={},
        ),
        "claim_reward": ContractSkill(
            skill_id="claim_reward",
            button_id="claim_reward",
            label_text="Claim Reward",
            preconditions=["quest_prereq_done==True"],
            postconditions=["ui_state==OK"],
            recovery={
                "PREREQ_NOT_DONE": "complete_prereq",
                "UI_DRIFT": "ncc_full_frame_relocalize",
            },
            failure_modes={
                "PREREQ_NOT_DONE": {"intended_gating": True, "severity": "info"},
            },
        ),
        "buy_sword": ContractSkill(
            skill_id="buy_sword",
            button_id="buy_sword",
            label_text="Buy Sword (100g)",
            preconditions=["inv_count<inv_cap", "gold>=100"],
            postconditions=["ui_state==OK"],
            recovery={"UI_DRIFT": "ncc_full_frame_relocalize"},
            failure_modes={
                "TIMEOUT_PENDING": {"intended_gating": False, "visual_stall": True, "ui_state": "WAITING_SPINNER"},
                "INVENTORY_FULL": {"intended_gating": True, "severity": "info"},
            },
        ),
        "talk_sage": ContractSkill(
            skill_id="talk_sage",
            button_id="talk_sage",
            label_text="Talk Sage",
            preconditions=["quest_prereq_done==True"],
            postconditions=["code==NPC_DIALOG_OPEN", "ui_state==OK"],
            recovery={
                "GATE_LOCKED_PREREQ": "complete_prereq",
                "UI_DRIFT": "ncc_full_frame_relocalize",
            },
            failure_modes={
                "GATE_LOCKED_PREREQ": {"intended_gating": True, "ui_state": "PREREQ_REQUIRED"},
            },
        ),
        "reconnect": ContractSkill(
            skill_id="reconnect",
            button_id="reconnect",
            label_text="Reconnect",
            preconditions=["logged_in"],
            postconditions=["code==RECONNECT_OK", "ui_state==OK"],
            recovery={"UI_DRIFT": "ncc_full_frame_relocalize"},
            failure_modes={},
        ),
    }


@dataclass(slots=True)
class SkillExecutionTrace:
    """Per-step outcome produced by :class:`ContractSkillRunner`."""

    skill_id: str
    mode: str  # "explore_distill" | "ncc_replay" | "ncc_self_heal"
    ok: bool
    decision: GatewayDecision
    ncc_score: float
    exploration_calls: int
    drift_heals: int
    precondition_ok: bool
    postcondition_ok: bool
    recovered_from_code: str = ""


class ContractSkillRunner:
    """Manages contract verification, NCC template distillation, and 1-step drift self-heal."""

    def __init__(self, store_dir: Path | str, *, ncc_threshold: float = 0.82) -> None:
        self.store_dir = Path(store_dir)
        self.patches_dir = self.store_dir / "patches"
        self.skills_path = self.store_dir / "skills.json"
        self.ncc_threshold = float(ncc_threshold)
        self.failure_memory = FailureMemoryStore(self.store_dir)
        self._skills: dict[str, ContractSkill] = default_arena_contracts()
        self._load()

    def _load(self) -> None:
        if not self.skills_path.is_file():
            return
        raw = json.loads(self.skills_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for sid, item in raw.items():
                if isinstance(item, dict):
                    self._skills[str(sid)] = ContractSkill.from_dict(item)

    def _save(self) -> None:
        self.store_dir.mkdir(parents=True, exist_ok=True)
        payload = {sid: skill.to_dict() for sid, skill in sorted(self._skills.items())}
        self.skills_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    def get_skill(self, skill_id: str) -> ContractSkill:
        return self._skills[skill_id]

    @staticmethod
    def _roi_around_norm(x_norm: int, y_norm: int) -> tuple[int, int, int, int]:
        # Button is 150x36 px (~312x112 norm); tight +/-180 x +/-80 norm ROI catches
        # stationary v1.0 layout while strictly failing on +60 px/+24 px drift.
        return (
            max(0, x_norm - 180),
            max(0, y_norm - 80),
            min(1000, x_norm + 180),
            min(1000, y_norm + 80),
        )

    def _crop_interior_button_patch(
        self,
        frame: Image.Image,
        x_norm: int,
        y_norm: int,
        skill_id: str,
    ) -> Path:
        cx = int(round((x_norm / 1000.0) * VIEWPORT_WIDTH))
        cy = int(round((y_norm / 1000.0) * VIEWPORT_HEIGHT))
        # Crop strictly inside the 150x36 button face (128x26 px) so dark canvas edges stay excluded.
        half_w = 64
        half_h = 13
        x1 = max(0, cx - half_w)
        y1 = max(0, cy - half_h)
        x2 = min(VIEWPORT_WIDTH, x1 + half_w * 2)
        y2 = min(VIEWPORT_HEIGHT, y1 + half_h * 2)
        patch = frame.convert("RGB").crop((x1, y1, x2, y2))
        self.patches_dir.mkdir(parents=True, exist_ok=True)
        patch_path = self.patches_dir / f"{skill_id}.png"
        patch.save(patch_path, format="PNG")
        return patch_path

    def check_preconditions(self, skill_id: str, hud: dict[str, Any]) -> tuple[bool, list[str]]:
        skill = self._skills[skill_id]
        unmet: list[str] = []
        for cond in skill.preconditions:
            if cond == "quest_prereq_done==True" and not bool(hud.get("quest_prereq_done")):
                unmet.append(cond)
            elif cond == "inv_count<inv_cap" and int(hud.get("inv_count", 0)) >= int(hud.get("inv_cap", 0)):
                unmet.append(cond)
            elif cond == "gold>=100" and int(hud.get("gold", 0)) < 100:
                unmet.append(cond)
        return (len(unmet) == 0, unmet)

    def check_postconditions(self, skill_id: str, decision: GatewayDecision) -> bool:
        skill = self._skills[skill_id]
        detail = decision.detail
        for cond in skill.postconditions:
            if cond == "ui_state==OK" and detail.get("ui_state") != "OK":
                return False
            if cond == "quest_prereq_done==True" and not bool(detail.get("quest_prereq_done")):
                return False
            if cond == "code==NPC_DIALOG_OPEN" and detail.get("code") != "NPC_DIALOG_OPEN":
                return False
            if cond == "code==RECONNECT_OK" and detail.get("code") != "RECONNECT_OK":
                return False
        return bool(decision.ok)

    def run_skill_click(
        self,
        skill_id: str,
        player_view: BlackBoxPlayerView,
        runtime: PatchworkRuntime,
        *,
        params: dict[str, Any] | None = None,
        ignore_preconditions: bool = False,
    ) -> SkillExecutionTrace:
        """Execute ``skill_id`` via NCC template replay, 1-step drift heal, or cold distillation."""
        skill = self._skills[skill_id]
        hud_before = player_view.hud_snapshot()
        pre_ok, _ = self.check_preconditions(skill_id, hud_before)
        if ignore_preconditions:
            pre_ok = True

        frame = player_view.grab_frame()
        skill.validation_stats["attempts"] = int(skill.validation_stats.get("attempts", 0)) + 1

        action_entry = skill.actions[0] if skill.actions else None
        patch_path = Path(str(action_entry["patch_path"])) if action_entry and action_entry.get("patch_path") else None

        # 1. Try <5ms localized NCC replay using distilled patch & ROI
        if action_entry is not None and patch_path is not None and patch_path.is_file():
            roi_raw = action_entry["roi_norm"]
            roi_norm = (int(roi_raw[0]), int(roi_raw[1]), int(roi_raw[2]), int(roi_raw[3]))
            with Image.open(patch_path) as patch_im:
                matched, score, cx_norm, cy_norm = match_patch_ncc(
                    frame,
                    patch_im,
                    roi_norm=roi_norm,
                    threshold=self.ncc_threshold,
                )
                if matched:
                    dec = runtime.execute(
                        "game.click_screen",
                        {"x_norm": cx_norm, "y_norm": cy_norm, **dict(params or {})},
                        target=skill.button_id,
                    )
                    post_ok = self.check_postconditions(skill_id, dec)
                    skill.validation_stats["hits"] = int(skill.validation_stats.get("hits", 0)) + (1 if post_ok else 0)
                    skill.validation_stats["localized_replays"] = int(
                        skill.validation_stats.get("localized_replays", 0)
                    ) + 1
                    skill.validation_stats["last_ncc_score"] = round(float(score), 4)
                    self._save()
                    return SkillExecutionTrace(
                        skill_id=skill_id,
                        mode="ncc_replay",
                        ok=bool(dec.ok and post_ok),
                        decision=dec,
                        ncc_score=float(score),
                        exploration_calls=0,
                        drift_heals=0,
                        precondition_ok=pre_ok,
                        postcondition_ok=post_ok,
                    )

                # 2. Localized ROI missed -> 1-step full-frame NCC self-heal!
                matched_full, full_score, new_x, new_y = match_patch_ncc(
                    frame,
                    patch_im,
                    roi_norm=None,
                    threshold=self.ncc_threshold,
                )
            if matched_full:
                dec = runtime.execute(
                    "game.click_screen",
                    {"x_norm": new_x, "y_norm": new_y, **dict(params or {})},
                    target=skill.button_id,
                )
                new_roi = self._roi_around_norm(new_x, new_y)
                layout_now = str(hud_before.get("layout_version", "v1.1"))
                action_entry["x_norm"] = int(new_x)
                action_entry["y_norm"] = int(new_y)
                action_entry["roi_norm"] = list(new_roi)
                action_entry["screen_phash"] = compute_image_phash(frame)
                skill.game_build = layout_now
                skill.validation_stats["drift_heals"] = int(skill.validation_stats.get("drift_heals", 0)) + 1
                skill.validation_stats["last_ncc_score"] = round(float(full_score), 4)
                skill.validation_stats["last_healed_build"] = layout_now
                post_ok = self.check_postconditions(skill_id, dec)
                if dec.detail.get("hit"):
                    skill.validation_stats["hits"] = int(skill.validation_stats.get("hits", 0)) + 1
                self._save()
                return SkillExecutionTrace(
                    skill_id=skill_id,
                    mode="ncc_self_heal",
                    ok=bool(dec.ok and post_ok),
                    decision=dec,
                    ncc_score=float(full_score),
                    exploration_calls=1,
                    drift_heals=1,
                    precondition_ok=pre_ok,
                    postcondition_ok=post_ok,
                )

        # 3. Cold bootstrap: visual exploration locate -> click -> distill RGB patch
        candidates = player_view.candidate_explore_regions()
        chosen: dict[str, Any] | None = None
        for cand in candidates:
            if str(cand.get("label", "")).strip() == skill.label_text:
                chosen = cand
                break
        if chosen is None:
            raise RuntimeError(f"Could not visually locate button label={skill.label_text!r}")

        cx_norm = int(chosen["x_norm"])
        cy_norm = int(chosen["y_norm"])
        dec = runtime.execute(
            "game.click_screen",
            {"x_norm": cx_norm, "y_norm": cy_norm, **dict(params or {})},
            target=skill.button_id,
        )
        post_ok = self.check_postconditions(skill_id, dec)
        if dec.detail.get("hit"):
            saved_patch = self._crop_interior_button_patch(frame, cx_norm, cy_norm, skill_id)
            skill.actions = [
                {
                    "kind": "click_ncc_anchor",
                    "x_norm": cx_norm,
                    "y_norm": cy_norm,
                    "roi_norm": list(self._roi_around_norm(cx_norm, cy_norm)),
                    "patch_path": str(saved_patch),
                    "screen_phash": compute_image_phash(frame),
                }
            ]
            skill.game_build = str(hud_before.get("layout_version", "v1.0"))
            skill.validation_stats["hits"] = int(skill.validation_stats.get("hits", 0)) + 1
            skill.validation_stats["last_ncc_score"] = 1.0
        self._save()
        return SkillExecutionTrace(
            skill_id=skill_id,
            mode="explore_distill",
            ok=bool(dec.ok and post_ok),
            decision=dec,
            ncc_score=1.0,
            exploration_calls=1,
            drift_heals=0,
            precondition_ok=pre_ok,
            postcondition_ok=post_ok,
        )


__all__ = [
    "ContractSkill",
    "ContractSkillRunner",
    "FailureEpisodeRecord",
    "FailureMemoryStore",
    "SkillExecutionTrace",
    "default_arena_contracts",
]
