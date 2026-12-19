"""Read-only local CharTyr 0.20.1 bridge. No port discovery, proxies, redirects or writes."""

from __future__ import annotations

import json
import math
from http.client import HTTPConnection
from typing import Any

Object = dict[str, Any]


def _object(value: Any) -> Object:
    if not isinstance(value, dict):
        raise TypeError("expected object")
    return value


def _index(value: Any) -> bool:
    return type(value) is int and value >= 0


def _rows(value: Any) -> list[Object]:
    if not isinstance(value, list):
        raise TypeError("expected array")
    return [_object(row) for row in value]


class LocalBridge:
    """Explicit opt-in only. The two public reads return the original JSON envelopes."""

    def __init__(self, port: int, timeout: float = 2.0):
        if not _index(port) or not 1 <= port <= 65535 or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("invalid port or timeout")
        self.port = port
        self.timeout = timeout

    def _get(self, path: str) -> Object:
        conn = HTTPConnection("127.0.0.1", self.port, timeout=self.timeout)
        try:
            conn.request("GET", path, headers={"Accept": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError(f"bridge HTTP {response.status}")
            limit = 2 * 1024 * 1024
            body = response.read(limit + 1)
            if len(body) > limit:
                raise ValueError("oversized bridge response")
            obj = _object(json.loads(body))
            if obj.get("ok") is not True:
                raise ValueError("bridge returned an error")
            _object(obj.get("data"))
            return obj
        finally:
            conn.close()

    def health(self) -> Object:
        data = self._get("/health")["data"]
        if data.get("service") != "sts2-ai-agent":
            raise ValueError("unexpected service")
        return {
            key: data.get(key)
            for key in (
                "game_version",
                "protocol_version",
                "mod_version",
                "process_id",
                "instance_role",
                "play_running",
                "status",
            )
        }

    def snapshot(self) -> Object:
        return self._get("/decision-snapshot")


def _project(row: Object, fields: str) -> Object:
    return {key: row[key] for key in fields.split() if key in row}


def normalize(envelope: Object) -> Object:
    """Project a single compact snapshot. No strategy hints, hidden piles or inferred legality."""
    if _object(envelope).get("ok") is not True:
        raise ValueError("bad envelope")
    data = _object(envelope.get("data"))
    state = _object(data.get("state"))
    actions = [a["name"] for a in _rows(data.get("available_actions"))]
    screen = state.get("screen")
    if not isinstance(screen, str) or not screen or not all(isinstance(a, str) for a in actions):
        raise ValueError("invalid screen or descriptors")
    result: Object = {
        "source": "decision-snapshot",
        "screen": screen,
        "turn": state.get("turn"),
        "run_id": state.get("run_id"),
        "request_id": envelope.get("request_id"),
        "schema_version": state.get("version"),
        "actions": actions,
        "candidates": [],
        "reason": "outside_combat",
    }
    if screen != "COMBAT":
        return result
    # Keep unreviewed schema versions visible, but withhold all proposals.
    if state.get("version") != 14:
        return {**result, "reason": "unsupported_schema"}
    if (
        state.get("multiplayer") is not None
        and _object(state["multiplayer"]).get("is_multiplayer") is not False
    ):
        return {**result, "reason": "multiplayer_or_unknown"}
    combat = _object(state.get("combat"))
    readiness = _object(combat.get("action_readiness"))
    hand, enemies = _rows(combat.get("hand")), _rows(combat.get("enemies"))
    result.update(
        player=_project(_object(combat.get("player")), "hp block energy stars focus"),
        hand=[
            _project(c, "i cid card_id line playable energy_cost star_cost target targets why") for c in hand
        ],
        enemies=[_project(e, "i enemy_id hp block intent intents alive hittable") for e in enemies],
        readiness=_project(readiness, "can_use_combat_actions actions_settled modal_open reason"),
    )
    if (
        state.get("in_combat") is not True
        or readiness.get("can_use_combat_actions") is not True
        or readiness.get("actions_settled") is not True
        or readiness.get("modal_open") is not False
        or any(
            readiness.get(k) is True
            for k in (
                "hand_in_card_play",
                "hand_in_card_selection",
                "is_paused",
                "player_actions_disabled",
                "combat_over_or_ending",
                "local_ready_to_end_turn",
                "ending_turn_phase_one",
                "ending_turn_phase_two",
            )
        )
    ):
        return {**result, "reason": "not_ready"}
    compact_actions = state.get("available_actions")
    if (
        "play_card" not in actions
        or not isinstance(compact_actions, list)
        or "play_card" not in compact_actions
    ):
        return {**result, "reason": "play_unavailable"}
    for group, key in ((hand, "i"), (hand, "cid"), (enemies, "i")):
        ids = [row.get(key) for row in group]
        if any(not _index(v) for v in ids) or len(set(ids)) != len(ids):
            return {**result, "reason": "ambiguous_identity"}
    valid = {e["i"] for e in enemies if e.get("alive") is True and e.get("hittable") is True}
    candidates = result["candidates"]
    for c in hand:
        if c.get("playable") is not True or "target" not in c:
            continue
        base = {"action": "play_card", "card_index": c["i"], "card_cid": c["cid"]}
        targets = c.get("targets")
        if c["target"] is None and targets == []:
            candidates.append(base)
        elif c["target"] == "enemy" and isinstance(targets, list):
            for target in sorted({i for i in targets if _index(i) and i in valid}):
                candidates.append({**base, "target_index": target})
    result["reason"] = "available" if candidates else "no_supported_play"
    return result
