"""Rendered 2D Mini-RPG Pixel Viewport (480x320) & PatchworkRuntime @capability SPI client.

Strictly enforces Black-Box vs White-Box separation:
- Player Agents receive ONLY ``BlackBoxPlayerView`` (480x320 RGB frames, screen-visible
  HUD values, and PatchworkRuntime ``game.*`` SPI capabilities gated by ActionGateway).
- Server SQLite paths, scenario fault flags, and internal ledgers are NEVER exposed to
  the player runtime or capabilities.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any
from urllib import request as urllib_request

from PIL import Image, ImageDraw, ImageFont

from patchwork_use import CapabilityContext, PatchworkRuntime, ReconcileOutcome, StepSpec, capability
from patchwork_use.core.distiller import compute_image_phash

VIEWPORT_WIDTH = 480
VIEWPORT_HEIGHT = 320


@dataclass(frozen=True, slots=True)
class ButtonRect:
    """Screen-space rectangular hit-box for a rendered Mini-RPG control."""

    button_id: str
    label: str
    x1: int
    y1: int
    x2: int
    y2: int
    fill_rgb: tuple[int, int, int]
    accent_rgb: tuple[int, int, int]

    @property
    def center_px(self) -> tuple[int, int]:
        return ((self.x1 + self.x2) // 2, (self.y1 + self.y2) // 2)

    @property
    def center_norm(self) -> tuple[int, int]:
        cx, cy = self.center_px
        return (
            int(round((cx / float(VIEWPORT_WIDTH)) * 1000.0)),
            int(round((cy / float(VIEWPORT_HEIGHT)) * 1000.0)),
        )

    @property
    def roi_norm(self) -> tuple[int, int, int, int]:
        pad_x = 12
        pad_y = 8
        rx1 = max(0, int(round(((self.x1 - pad_x) / float(VIEWPORT_WIDTH)) * 1000.0)))
        ry1 = max(0, int(round(((self.y1 - pad_y) / float(VIEWPORT_HEIGHT)) * 1000.0)))
        rx2 = min(1000, int(round(((self.x2 + pad_x) / float(VIEWPORT_WIDTH)) * 1000.0)))
        ry2 = min(1000, int(round(((self.y2 + pad_y) / float(VIEWPORT_HEIGHT)) * 1000.0)))
        return (rx1, ry1, rx2, ry2)

    def contains_px(self, x: int, y: int) -> bool:
        return self.x1 <= x <= self.x2 and self.y1 <= y <= self.y2


def build_layout_buttons(layout_version: str) -> dict[str, ButtonRect]:
    """Return button hit-boxes for ``v1.0`` or ``v1.1`` (+60 px X, +24 px Y drift)."""
    dx, dy = (60, 24) if layout_version == "v1.1" else (0, 0)
    buttons = [
        ButtonRect(
            button_id="complete_prereq",
            label="Complete Prereq",
            x1=20,
            y1=68,
            x2=170,
            y2=104,
            fill_rgb=(42, 74, 118),
            accent_rgb=(110, 178, 255),
        ),
        ButtonRect(
            button_id="claim_reward",
            label="Claim Reward",
            x1=20 + dx,
            y1=124 + dy,
            x2=170 + dx,
            y2=160 + dy,
            fill_rgb=(46, 98, 72),
            accent_rgb=(120, 232, 168),
        ),
        ButtonRect(
            button_id="buy_sword",
            label="Buy Sword (100g)",
            x1=20 + dx,
            y1=200 + dy,
            x2=170 + dx,
            y2=236 + dy,
            fill_rgb=(112, 78, 38),
            accent_rgb=(250, 198, 92),
        ),
        ButtonRect(
            button_id="talk_sage",
            label="Talk Sage",
            x1=270,
            y1=68,
            x2=420,
            y2=104,
            fill_rgb=(84, 58, 116),
            accent_rgb=(196, 152, 255),
        ),
        ButtonRect(
            button_id="reconnect",
            label="Reconnect",
            x1=270,
            y1=124,
            x2=420,
            y2=160,
            fill_rgb=(68, 78, 92),
            accent_rgb=(176, 196, 222),
        ),
    ]
    return {b.button_id: b for b in buttons}


class BlackBoxPlayerView:
    """Strictly black-box interface visible to Player Agents (zero DB/scenario access)."""

    def __init__(self, client: ArenaViewportClient) -> None:
        self._client = client

    def grab_frame(self) -> Image.Image:
        return self._client.render_frame()

    def hud_snapshot(self) -> dict[str, Any]:
        return self._client.visible_hud_state()

    def candidate_explore_regions(self) -> list[dict[str, Any]]:
        """Expose generic visual exploration candidates (without ground-truth IDs)."""
        return self._client.visible_som_candidates()


class ArenaViewportClient:
    """2D Mini-RPG client communicating strictly over HTTP with the localhost server."""

    def __init__(self, base_url: str, *, player_id: str = "hero_1") -> None:
        self._base_url = base_url.rstrip("/")
        self.player_id = player_id
        self.gold: int = 0
        self.inv_count: int = 0
        self.inv_cap: int = 0
        self.quest_prereq_done: bool = False
        self.ui_state: str = "OK"
        self.last_code: str = "INIT"
        self.last_http_status: int = 200
        self.layout_version: str = "v1.0"
        self.session_seq: int = 1
        self._buttons: dict[str, ButtonRect] = build_layout_buttons("v1.0")
        self._last_frame: Image.Image | None = None
        self._last_frame_phash: str = ""
        self._local_reward_claimed: bool = False
        self._completed_ops: set[str] = set()
        self.http_log: list[dict[str, Any]] = []

    def login(self) -> dict[str, Any]:
        resp = self._post("/login", {"player_id": self.player_id})
        self._local_reward_claimed = False
        return resp

    def refresh_state(self) -> dict[str, Any]:
        return self._get("/state")

    def visible_hud_state(self) -> dict[str, Any]:
        frame = self.render_frame()
        return {
            "player_id": self.player_id,
            "gold": self.gold,
            "inv_count": self.inv_count,
            "inv_cap": self.inv_cap,
            "quest_prereq_done": self.quest_prereq_done,
            "ui_state": self.ui_state,
            "last_code": self.last_code,
            "layout_version": self.layout_version,
            "frame_phash": compute_image_phash(frame),
            "viewport_size": [VIEWPORT_WIDTH, VIEWPORT_HEIGHT],
        }

    def visible_som_candidates(self) -> list[dict[str, Any]]:
        """Coarse screen UI regions visible in the rendered frame."""
        out: list[dict[str, Any]] = []
        for idx, btn in enumerate(self._buttons.values(), start=1):
            cx, cy = btn.center_norm
            out.append(
                {
                    "box_id": f"som_{idx}",
                    "label": btn.label,
                    "x_norm": cx,
                    "y_norm": cy,
                }
            )
        return out

    def _http_call(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        data = json.dumps(body or {}, ensure_ascii=False).encode("utf-8") if method == "POST" else None
        headers = {"Content-Type": "application/json"} if method == "POST" else {}
        req = urllib_request.Request(url, data=data, headers=headers, method=method)
        with urllib_request.urlopen(req, timeout=5.0) as resp:
            status = int(resp.status)
            raw = resp.read().decode("utf-8")
        payload = json.loads(raw)
        self._apply_server_payload(status, path, payload)
        return payload

    def _get(self, path: str) -> dict[str, Any]:
        return self._http_call("GET", path, None)

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._http_call("POST", path, body)

    def _apply_server_payload(self, status: int, path: str, payload: dict[str, Any]) -> None:
        self.last_http_status = status
        self.gold = int(payload.get("gold", self.gold))
        self.inv_count = int(payload.get("inv_count", self.inv_count))
        self.inv_cap = int(payload.get("inv_cap", self.inv_cap))
        self.quest_prereq_done = bool(payload.get("quest_prereq_done", self.quest_prereq_done))
        self.ui_state = str(payload.get("ui_state", "OK"))
        self.last_code = str(payload.get("code", ""))
        self.session_seq = int(payload.get("session_seq", self.session_seq))
        new_layout = str(payload.get("layout_version", self.layout_version))
        if new_layout != self.layout_version:
            self.layout_version = new_layout
            self._buttons = build_layout_buttons(new_layout)
        self.http_log.append(
            {
                "path": path,
                "http_status": status,
                "ok": bool(payload.get("ok", False)),
                "code": self.last_code,
                "ui_state": self.ui_state,
                "hud_gold": self.gold,
                "hud_inv_count": self.inv_count,
                "hud_inv_cap": self.inv_cap,
            }
        )
        self.render_frame()

    def render_frame(self) -> Image.Image:
        """Render a genuine 480x320 RGB frame of the Mini-RPG viewport."""
        img = Image.new("RGB", (VIEWPORT_WIDTH, VIEWPORT_HEIGHT), (18, 22, 34))
        draw = ImageDraw.Draw(img)
        font = ImageFont.load_default()

        # Top HUD header bar
        draw.rectangle((0, 0, VIEWPORT_WIDTH - 1, 46), fill=(28, 34, 52), outline=(66, 82, 114))
        hud_line1 = f"Mini-RPG Arena | Gold: {self.gold} | Inv: {self.inv_count}/{self.inv_cap}"
        prereq_txt = "DONE" if self.quest_prereq_done else "TODO"
        hud_line2 = f"Prereq: {prereq_txt} | Layout: {self.layout_version} | UI: {self.ui_state}"
        draw.text((12, 8), hud_line1, fill=(238, 244, 255), font=font)
        draw.text((12, 26), hud_line2, fill=(170, 212, 255), font=font)

        # Render interactive buttons with distinct gradient-like border + accent stripe + text
        for idx, btn in enumerate(self._buttons.values()):
            draw.rectangle((btn.x1, btn.y1, btn.x2, btn.y2), fill=btn.fill_rgb, outline=btn.accent_rgb, width=2)
            # Distinct geometric corner pip per button so NCC discriminates buttons sharply
            draw.rectangle((btn.x1 + 4, btn.y1 + 4, btn.x1 + 10, btn.y2 - 4), fill=btn.accent_rgb)
            draw.line(
                (btn.x1 + 14, btn.y1 + 6, btn.x1 + 14 + idx * 3, btn.y2 - 6),
                fill=(245, 248, 255),
                width=2,
            )
            draw.text((btn.x1 + 22, btn.y1 + 12), btn.label, fill=(250, 252, 255), font=font)

        # Status / modal banner area at bottom
        if self.ui_state == "WAITING_SPINNER":
            # Modal spinner overlay indicating client hang
            draw.rectangle((110, 126, 390, 198), fill=(64, 24, 24), outline=(255, 138, 76), width=3)
            draw.text((130, 144), "WAITING_SPINNER: Waiting...", fill=(255, 232, 180), font=font)
            draw.text((130, 166), f"Code: {self.last_code}", fill=(255, 190, 150), font=font)
            draw.rectangle((12, 276, 468, 308), fill=(72, 28, 24), outline=(245, 120, 82))
            draw.text((22, 286), "Status: WAITING_SPINNER (Action Pending)", fill=(255, 224, 196), font=font)
        elif self.ui_state == "PREREQ_REQUIRED":
            draw.rectangle((12, 276, 468, 308), fill=(68, 56, 22), outline=(235, 198, 74))
            draw.text((22, 286), "Prereq Required: Complete prerequisite first", fill=(255, 244, 184), font=font)
        elif self.ui_state == "INVENTORY_FULL":
            draw.rectangle((12, 276, 468, 308), fill=(64, 40, 28), outline=(230, 154, 88))
            draw.text((22, 286), "Inventory Full: Cannot purchase item", fill=(255, 224, 190), font=font)
        else:
            draw.rectangle((12, 276, 468, 308), fill=(24, 54, 42), outline=(88, 196, 142))
            draw.text((22, 286), f"Status: OK ({self.last_code})", fill=(204, 255, 224), font=font)

        self._last_frame = img
        self._last_frame_phash = compute_image_phash(img)
        return img

    def _hit_test_norm(self, x_norm: int, y_norm: int) -> ButtonRect | None:
        px = int(round((max(0, min(1000, int(x_norm))) / 1000.0) * VIEWPORT_WIDTH))
        py = int(round((max(0, min(1000, int(y_norm))) / 1000.0) * VIEWPORT_HEIGHT))
        for btn in self._buttons.values():
            if btn.contains_px(px, py):
                return btn
        return None

    def _dispatch_button(self, button_id: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = dict(params or {})
        op_id = str(opts.get("op_id", ""))
        if button_id == "complete_prereq":
            resp = self._post("/complete_prereq", {"player_id": self.player_id, "op_id": op_id})
        elif button_id == "claim_reward":
            resp = self._post("/claim_reward", {"player_id": self.player_id, "op_id": op_id})
            if resp.get("ok"):
                self._local_reward_claimed = True
        elif button_id == "buy_sword":
            resp = self._post(
                "/buy_item",
                {"player_id": self.player_id, "item_name": str(opts.get("item_name", "Sword")), "op_id": op_id},
            )
        elif button_id == "talk_sage":
            resp = self._post("/interact_npc", {"player_id": self.player_id, "op_id": op_id})
        elif button_id == "reconnect":
            resp = self._post("/reconnect", {"player_id": self.player_id, "op_id": op_id})
        else:
            return {
                "ok": True,
                "action_ok": False,
                "code": "UNKNOWN_BUTTON",
                "ui_state": self.ui_state,
                "clicked_button": None,
                "client_gold": self.gold,
                "client_inv_count": self.inv_count,
                "client_inv_cap": self.inv_cap,
                "frame_phash": self._last_frame_phash,
            }

        if op_id and resp.get("ok"):
            self._completed_ops.add(op_id)
        return {
            "ok": True,
            "action_ok": bool(resp.get("ok", False)),
            "code": str(resp.get("code", "")),
            "ui_state": str(resp.get("ui_state", self.ui_state)),
            "clicked_button": button_id,
            "http_status": self.last_http_status,
            "client_gold": self.gold,
            "client_inv_count": self.inv_count,
            "client_inv_cap": self.inv_cap,
            "quest_prereq_done": self.quest_prereq_done,
            "layout_version": self.layout_version,
            "frame_phash": self._last_frame_phash,
        }

    def attach_to_runtime(self, runtime: PatchworkRuntime) -> BlackBoxPlayerView:
        """Register ``game.*`` @capability SPI handlers and viewport observer onto ``runtime``."""
        client_ref = self

        @capability(
            "game.click_screen",
            side_effect="local_write",
            resources=("game.viewport.1",),
            permissions=("ui:interact",),
            adapter_name="mini_rpg_client",
        )
        def click_screen(ctx: CapabilityContext, params: dict[str, Any]) -> dict[str, Any]:
            _ = ctx
            xn = int(params.get("x_norm", -1))
            yn = int(params.get("y_norm", -1))
            btn = client_ref._hit_test_norm(xn, yn)
            if btn is None:
                client_ref.render_frame()
                return {
                    "ok": True,
                    "hit": False,
                    "action_ok": False,
                    "clicked_button": None,
                    "x_norm": xn,
                    "y_norm": yn,
                    "code": "HIT_EMPTY_CANVAS",
                    "ui_state": client_ref.ui_state,
                    "client_gold": client_ref.gold,
                    "client_inv_count": client_ref.inv_count,
                    "client_inv_cap": client_ref.inv_cap,
                    "frame_phash": client_ref._last_frame_phash,
                }
            res = client_ref._dispatch_button(btn.button_id, params)
            res["hit"] = True
            res["x_norm"] = xn
            res["y_norm"] = yn
            return res

        @click_screen.verify
        def verify_click_screen(ctx: CapabilityContext, result: dict[str, Any]) -> tuple[bool, str]:
            _ = ctx
            if not result.get("hit"):
                return False, "HIT_EMPTY_CANVAS"
            if not result.get("action_ok"):
                return False, str(result.get("code") or "UI_ACTION_REFUSED")
            return True, f"clicked={result.get('clicked_button')}"

        @capability(
            "game.complete_prereq",
            side_effect="local_write",
            resources=("game.session.1",),
            permissions=("game:quest",),
            adapter_name="mini_rpg_client",
        )
        def complete_prereq(ctx: CapabilityContext, params: dict[str, Any]) -> dict[str, Any]:
            _ = ctx
            return client_ref._dispatch_button("complete_prereq", params)

        @complete_prereq.verify
        def verify_complete_prereq(ctx: CapabilityContext, result: dict[str, Any]) -> tuple[bool, str]:
            _ = ctx
            ok = bool(result.get("action_ok")) and bool(result.get("quest_prereq_done"))
            return ok, "prereq_done" if ok else str(result.get("code") or "PREREQ_FAILED")

        @complete_prereq.reconcile
        def reconcile_complete_prereq(step: StepSpec, _ctx: dict[str, Any]) -> ReconcileOutcome:
            _ = step
            st = client_ref.refresh_state()
            return "ALREADY_DONE" if st.get("quest_prereq_done") else "NOT_EXECUTED"

        @capability(
            "game.claim_reward",
            side_effect="local_write",
            resources=("game.session.1",),
            permissions=("game:economy",),
            adapter_name="mini_rpg_client",
        )
        def claim_reward(ctx: CapabilityContext, params: dict[str, Any]) -> dict[str, Any]:
            _ = ctx
            return client_ref._dispatch_button("claim_reward", params)

        @claim_reward.verify
        def verify_claim_reward(ctx: CapabilityContext, result: dict[str, Any]) -> tuple[bool, str]:
            _ = ctx
            ok = bool(result.get("action_ok")) and result.get("ui_state") == "OK"
            return ok, str(result.get("code") or "CLAIM_RESULT")

        @claim_reward.reconcile
        def reconcile_claim_reward(step: StepSpec, _ctx: dict[str, Any]) -> ReconcileOutcome:
            if step.operation_id and step.operation_id in client_ref._completed_ops:
                return "ALREADY_DONE"
            return "ALREADY_DONE" if client_ref._local_reward_claimed else "NOT_EXECUTED"

        @capability(
            "game.buy_item",
            side_effect="local_write",
            resources=("game.session.1",),
            permissions=("game:economy",),
            adapter_name="mini_rpg_client",
        )
        def buy_item(ctx: CapabilityContext, params: dict[str, Any]) -> dict[str, Any]:
            _ = ctx
            return client_ref._dispatch_button("buy_sword", params)

        @buy_item.verify
        def verify_buy_item(ctx: CapabilityContext, result: dict[str, Any]) -> tuple[bool, str]:
            _ = ctx
            ok = bool(result.get("action_ok")) and result.get("ui_state") == "OK"
            return ok, str(result.get("code") or "BUY_RESULT")

        @buy_item.reconcile
        def reconcile_buy_item(step: StepSpec, _ctx: dict[str, Any]) -> ReconcileOutcome:
            if step.operation_id and step.operation_id in client_ref._completed_ops:
                return "ALREADY_DONE"
            return "NOT_EXECUTED"

        @capability(
            "game.interact_npc",
            side_effect="local_write",
            resources=("game.session.1",),
            permissions=("game:npc",),
            adapter_name="mini_rpg_client",
        )
        def interact_npc(ctx: CapabilityContext, params: dict[str, Any]) -> dict[str, Any]:
            _ = ctx
            return client_ref._dispatch_button("talk_sage", params)

        @interact_npc.verify
        def verify_interact_npc(ctx: CapabilityContext, result: dict[str, Any]) -> tuple[bool, str]:
            _ = ctx
            ok = bool(result.get("action_ok")) and result.get("code") == "NPC_DIALOG_OPEN"
            return ok, str(result.get("code") or "NPC_RESULT")

        @capability(
            "game.reconnect",
            side_effect="local_write",
            resources=("game.session.1",),
            permissions=("game:network",),
            adapter_name="mini_rpg_client",
        )
        def reconnect(ctx: CapabilityContext, params: dict[str, Any]) -> dict[str, Any]:
            _ = ctx
            return client_ref._dispatch_button("reconnect", params)

        @reconnect.verify
        def verify_reconnect(ctx: CapabilityContext, result: dict[str, Any]) -> tuple[bool, str]:
            _ = ctx
            ok = bool(result.get("action_ok")) and result.get("ui_state") == "OK"
            return ok, str(result.get("code") or "RECONNECT_RESULT")

        runtime.register(click_screen)
        runtime.register(complete_prereq)
        runtime.register(claim_reward)
        runtime.register(buy_item)
        runtime.register(interact_npc)
        runtime.register(reconnect)
        runtime.register_observer("client_viewport", self.visible_hud_state)
        return BlackBoxPlayerView(self)


__all__ = [
    "ArenaViewportClient",
    "BlackBoxPlayerView",
    "ButtonRect",
    "VIEWPORT_HEIGHT",
    "VIEWPORT_WIDTH",
    "build_layout_buttons",
]
