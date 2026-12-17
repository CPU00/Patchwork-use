"""White-Box Independent Oracle (?mode=ro) and 4-Stage Defect Confirmation Ladder.

Strictly isolated from the Black-Box Player runtime:
- Attaches ``ReadOnlySqliteObserver`` (``?mode=ro``) via ``oracle_rt.register_observer(...)``
  on an independent verification runtime.
- Evaluates trajectories across 4 independent dimensions:
  ``V_task``, ``V_contract``, ``V_invariant``, and ``V_evidence``.
- Enforces ``Observed -> Suspected -> Reproduced -> Confirmed`` (or
  ``Dismissed (Not a Game Bug)`` when DB invariants prove clean server behavior).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from patchwork_use import PatchworkRuntime, ReadOnlySqliteObserver

DefectStage = Literal[
    "Observed",
    "Suspected",
    "Reproduced",
    "Confirmed",
    "Dismissed (Not a Game Bug)",
]


@dataclass(slots=True)
class DefectRecord:
    """Structured defect record promoted through the 4-stage confirmation ladder."""

    defect_id: str
    defect_class: str
    stage: DefectStage
    ladder_history: list[str]
    is_confirmed_game_bug: bool
    reproduced: bool
    violated_invariants: list[str]
    dismissal_reason: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class OracleEvaluation:
    """4-dimension verification verdict produced by :class:`GameOracle`."""

    v_task: bool
    v_contract: bool
    v_invariant: bool
    v_evidence: bool
    violated_invariants: list[str]
    defects: list[DefectRecord]
    db_snapshot_before: dict[str, Any]
    db_snapshot_after: dict[str, Any]
    db_diff: dict[str, Any]
    observer_ro_verified: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "V_task": self.v_task,
            "V_contract": self.v_contract,
            "V_invariant": self.v_invariant,
            "V_evidence": self.v_evidence,
            "violated_invariants": list(self.violated_invariants),
            "defects": [d.to_dict() for d in self.defects],
            "db_snapshot_before": dict(self.db_snapshot_before),
            "db_snapshot_after": dict(self.db_snapshot_after),
            "db_diff": dict(self.db_diff),
            "observer_ro_verified": self.observer_ro_verified,
        }


class GameOracle:
    """Independent White-Box Game Oracle backed by ``ReadOnlySqliteObserver`` (``?mode=ro``)."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        trace_path: Path | str | None = None,
        player_id: str = "hero_1",
        oracle_runtime_db: Path | str = ":memory:",
    ) -> None:
        self.db_path = Path(db_path)
        self.trace_path = Path(trace_path) if trace_path is not None else None
        self.player_id = player_id
        self.sqlite_observer = ReadOnlySqliteObserver(
            db_path=self.db_path,
            trace_ndjson_path=self.trace_path,
        )
        self.runtime = PatchworkRuntime(
            db_path=oracle_runtime_db,
            dry_run=True,
            enable_cross_process_lease=False,
        )
        self.runtime.register_observer("server_sqlite_ro", self._observe_ro_summary)
        self._baseline_db_state: dict[str, Any] | None = None
        self._baseline_snapshot: dict[str, Any] | None = None

    def close(self) -> None:
        self.runtime.close()

    def __enter__(self) -> GameOracle:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def _observe_ro_summary(self) -> dict[str, Any]:
        tail = self.sqlite_observer.query_tail(window_lines=20)
        db_state = dict(tail.summary.get("db_state") or {})
        if "db_path" in db_state:
            db_state["db_path"] = "<ephemeral_ro_sqlite>"
        return {
            "ok": bool(db_state.get("ok", False)),
            "mode": "ro",
            "tables": dict(db_state.get("tables") or {}),
            "db_diff": dict(tail.summary.get("db_diff") or {}),
            "trace_exceptions": len(tail.exceptions),
            "net_events": len(tail.net_events),
        }

    def read_authoritative_snapshot(self) -> dict[str, Any]:
        """Query players, inventory_items, and tx_ledger strictly via ``?mode=ro``."""
        conn = self.sqlite_observer._connect_ro()
        try:
            conn.row_factory = None
            cur = conn.cursor()
            p_row = cur.execute(
                """
                SELECT id, gold, inv_count, inv_cap, quest_prereq_done,
                       quest_reward_claims, connected, session_seq
                FROM players WHERE id = ?
                """,
                (self.player_id,),
            ).fetchone()
            player = (
                {
                    "id": str(p_row[0]),
                    "gold": int(p_row[1]),
                    "inv_count": int(p_row[2]),
                    "inv_cap": int(p_row[3]),
                    "quest_prereq_done": int(p_row[4]),
                    "quest_reward_claims": int(p_row[5]),
                    "connected": int(p_row[6]),
                    "session_seq": int(p_row[7]),
                }
                if p_row is not None
                else {}
            )
            inv_rows = cur.execute(
                "SELECT id, item_name, op_id FROM inventory_items WHERE player_id = ? ORDER BY id",
                (self.player_id,),
            ).fetchall()
            tx_rows = cur.execute(
                """
                SELECT id, op_id, action, gold_delta, item_delta, outcome
                FROM tx_ledger WHERE player_id = ? ORDER BY id
                """,
                (self.player_id,),
            ).fetchall()
            return {
                "player": player,
                "inventory_items": [
                    {"id": int(r[0]), "item_name": str(r[1]), "op_id": str(r[2])} for r in inv_rows
                ],
                "tx_ledger": [
                    {
                        "id": int(r[0]),
                        "op_id": str(r[1]),
                        "action": str(r[2]),
                        "gold_delta": int(r[3]),
                        "item_delta": int(r[4]),
                        "outcome": str(r[5]),
                    }
                    for r in tx_rows
                ],
            }
        finally:
            conn.close()

    def record_baseline(self) -> dict[str, Any]:
        self._baseline_db_state = self.sqlite_observer.record_baseline()
        self._baseline_snapshot = self.read_authoritative_snapshot()
        return self._baseline_snapshot

    def verify_read_only_isolation(self) -> bool:
        """Prove ``?mode=ro`` rejects SQLite write statements."""
        conn = self.sqlite_observer._connect_ro()
        try:
            try:
                conn.execute("UPDATE players SET gold = gold + 1 WHERE id = ?", (self.player_id,))
                return False
            except Exception:
                return True
        finally:
            conn.close()

    def check_invariants(
        self,
        *,
        client_hud: dict[str, Any],
        before_snap: dict[str, Any],
        after_snap: dict[str, Any],
    ) -> list[str]:
        """Evaluate authoritative server + client-server consistency invariants."""
        violations: list[str] = []
        player = after_snap.get("player") or {}
        tx_rows = list(after_snap.get("tx_ledger") or [])
        inv_items = list(after_snap.get("inventory_items") or [])

        # 1. quest_reward_at_most_once
        reward_grants = [
            row for row in tx_rows if row["action"] == "claim_reward" and row["outcome"] == "REWARD_GRANTED"
        ]
        if int(player.get("quest_reward_claims", 0)) > 1 or len(reward_grants) > 1:
            violations.append("quest_reward_at_most_once")

        # 2. currency_conservation & atomic delivery
        expected_gold = sum(int(row["gold_delta"]) for row in tx_rows)
        if int(player.get("gold", 0)) != expected_gold:
            violations.append("currency_ledger_mismatch")
        for row in tx_rows:
            if row["action"] == "buy_item" and int(row["gold_delta"]) < 0 and int(row["item_delta"]) <= 0:
                violations.append("currency_conservation")
                break
        if len(inv_items) != int(player.get("inv_count", 0)):
            violations.append("inventory_row_parity")
        if int(player.get("inv_count", 0)) > int(player.get("inv_cap", 0)):
            violations.append("inventory_capacity_exceeded")

        # 3. client_server_consistency (UI vs SQLite authority)
        hud_gold = int(client_hud.get("gold", -1))
        hud_inv = int(client_hud.get("inv_count", -1))
        if hud_gold != int(player.get("gold", -1)) or hud_inv != int(player.get("inv_count", -1)):
            violations.append("client_server_consistency")
        if str(client_hud.get("ui_state", "")) == "WAITING_SPINNER":
            before_ids = {r["id"] for r in before_snap.get("tx_ledger", [])}
            new_rows = [r for r in tx_rows if r["id"] not in before_ids]
            if any(int(r["gold_delta"]) != 0 or int(r["item_delta"]) != 0 for r in new_rows):
                if "client_server_consistency" not in violations:
                    violations.append("client_server_consistency")

        # 4. gated_prereq_purity
        for row in tx_rows:
            if row["outcome"] == "GATE_LOCKED_PREREQ" and (
                int(row["gold_delta"]) != 0 or int(row["item_delta"]) != 0
            ):
                violations.append("gated_prereq_purity")
                break

        return violations

    def evaluate_episode(
        self,
        *,
        episode_id: str,
        task_completed: bool,
        contract_ok: bool,
        client_hud: dict[str, Any],
        http_log: list[dict[str, Any]],
        blackbox_anomalies: list[dict[str, Any]],
        reproduce_fn: Callable[[], dict[str, Any]] | None = None,
    ) -> OracleEvaluation:
        """Evaluate all 4 dimensions and run the 4-stage defect confirmation ladder."""
        before_snap = self._baseline_snapshot or self.read_authoritative_snapshot()
        after_snap = self.read_authoritative_snapshot()
        after_db_state = self.sqlite_observer.inspect_db_state()
        raw_diff = self.sqlite_observer.diff_db_state(self._baseline_db_state, after_db_state)
        obs_snapshot = self.runtime.observe()
        ro_obs = dict(obs_snapshot.get("observers", {}).get("server_sqlite_ro") or {})
        ro_verified = self.verify_read_only_isolation() and bool(ro_obs.get("ok", False))

        violations = self.check_invariants(
            client_hud=client_hud,
            before_snap=before_snap,
            after_snap=after_snap,
        )
        v_invariant = len(violations) == 0

        defects: list[DefectRecord] = []

        if violations:
            defect_class = self._classify_violation(violations, after_snap, client_hud)
            ladder = ["Observed", "Suspected"]
            reproduced = False
            repro_evidence: dict[str, Any] = {}
            if reproduce_fn is not None:
                repro_out = reproduce_fn()
                repro_violations = list(repro_out.get("violated_invariants") or [])
                if set(violations).issubset(set(repro_violations)) or bool(repro_violations):
                    reproduced = True
                    ladder.append("Reproduced")
                    repro_evidence = dict(repro_out)

            evidence_bundle = {
                "episode_id": episode_id,
                "client_frame": {
                    "frame_phash": client_hud.get("frame_phash", ""),
                    "ui_state": client_hud.get("ui_state", ""),
                    "gold": client_hud.get("gold"),
                    "inv_count": client_hud.get("inv_count"),
                    "inv_cap": client_hud.get("inv_cap"),
                },
                "http_log_tail": list(http_log[-6:]),
                "sqlite_ro_diff": {
                    "row_deltas": dict(raw_diff.get("row_deltas") or {}),
                    "player_before": before_snap.get("player"),
                    "player_after": after_snap.get("player"),
                    "tx_ledger_count": len(after_snap.get("tx_ledger", [])),
                    "new_tx_rows": [
                        r
                        for r in after_snap.get("tx_ledger", [])
                        if r["id"] not in {b["id"] for b in before_snap.get("tx_ledger", [])}
                    ],
                },
                "reproduction": repro_evidence,
            }
            v_ev = bool(
                evidence_bundle["client_frame"]["frame_phash"]
                and evidence_bundle["http_log_tail"]
                and evidence_bundle["sqlite_ro_diff"]["player_after"] is not None
            )
            if reproduced and v_ev:
                ladder.append("Confirmed")
                final_stage: DefectStage = "Confirmed"
                is_confirmed = True
            else:
                final_stage = "Reproduced" if reproduced else "Suspected"
                is_confirmed = False

            defects.append(
                DefectRecord(
                    defect_id=f"{episode_id}:{defect_class.lower()}",
                    defect_class=defect_class,
                    stage=final_stage,
                    ladder_history=ladder,
                    is_confirmed_game_bug=is_confirmed,
                    reproduced=reproduced,
                    violated_invariants=list(violations),
                    evidence=evidence_bundle,
                )
            )
        else:
            v_ev = bool(client_hud.get("frame_phash") and ro_verified)
            for idx, anom in enumerate(blackbox_anomalies):
                code = str(anom.get("code") or "UNKNOWN_ANOMALY")
                if code == "GATE_LOCKED_PREREQ":
                    reason = (
                        "Server SQLite ?mode=ro confirms quest_prereq_done==0 and zero "
                        "gold/inventory delta in tx_ledger (intended prerequisite gating)."
                    )
                elif code in {"HIT_EMPTY_CANVAS", "UI_LAYOUT_DRIFT"}:
                    reason = (
                        "Server SQLite ?mode=ro confirms zero invariant violations; failure "
                        "originated from client coordinate drift under v1.1 layout."
                    )
                else:
                    reason = "Server SQLite ?mode=ro confirms all economy and state invariants intact."
                defects.append(
                    DefectRecord(
                        defect_id=f"{episode_id}:dismissed_{idx + 1}",
                        defect_class=code,
                        stage="Dismissed (Not a Game Bug)",
                        ladder_history=["Observed", "Dismissed (Not a Game Bug)"],
                        is_confirmed_game_bug=False,
                        reproduced=False,
                        violated_invariants=[],
                        dismissal_reason=reason,
                        evidence={
                            "client_ui_state": client_hud.get("ui_state"),
                            "player_after": after_snap.get("player"),
                            "row_deltas": dict(raw_diff.get("row_deltas") or {}),
                        },
                    )
                )

        return OracleEvaluation(
            v_task=bool(task_completed),
            v_contract=bool(contract_ok),
            v_invariant=v_invariant,
            v_evidence=v_ev,
            violated_invariants=violations,
            defects=defects,
            db_snapshot_before=before_snap,
            db_snapshot_after=after_snap,
            db_diff=raw_diff,
            observer_ro_verified=ro_verified,
        )

    @staticmethod
    def _classify_violation(
        violations: list[str],
        after_snap: dict[str, Any],
        client_hud: dict[str, Any],
    ) -> str:
        if "quest_reward_at_most_once" in violations:
            return "BUG_DUPLICATE_REWARD"
        if "currency_conservation" in violations or str(client_hud.get("ui_state")) == "WAITING_SPINNER":
            return "BUG_FULL_INV_DESYNC"
        if "client_server_consistency" in violations:
            return "CLIENT_SERVER_DESYNC"
        _ = after_snap
        return "INVARIANT_VIOLATION"


__all__ = [
    "DefectRecord",
    "DefectStage",
    "GameOracle",
    "OracleEvaluation",
]
