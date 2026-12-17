"""Tests for v0.2.0 durable SQLite WAL runtime, event store, and unified budget controller."""

from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import Any

from patchwork_use.core.config import CostBudgetConfig
from patchwork_use.core.cost_guard import CostGuard
from patchwork_use.runtime import (
    BudgetController,
    EventRecord,
    EventStore,
    ReconcileOutcome,
    StepSpec,
    TaskEngine,
    TaskSpec,
)


def test_event_store_wal_append_query_and_replay(tmp_path: Path) -> None:
    db_path = tmp_path / "events.db"
    store = EventStore(db_path)
    try:
        r1 = store.append("stream-a", "counter.add", {"delta": 3})
        r2 = store.append("stream-b", "note.created", {"text": "hello"})
        r3 = store.append("stream-a", "counter.add", {"delta": 7})
        r4 = store.append("stream-a", "counter.mul", {"factor": 2})

        assert r1.seq < r2.seq < r3.seq < r4.seq
        assert r1.timestamp_ns > 0
        assert r1.to_dict()["payload"] == {"delta": 3}

        # Verify SQLite WAL mode is active
        conn = sqlite3.connect(str(db_path))
        try:
            mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
            assert mode == "wal"
        finally:
            conn.close()

        # Filtered queries
        only_a = store.query(stream_id="stream-a")
        assert [e.seq for e in only_a] == [r1.seq, r3.seq, r4.seq]

        only_add = store.query(stream_id="stream-a", kind="counter.add")
        assert [e.seq for e in only_add] == [r1.seq, r3.seq]

        after_r2 = store.query(after_seq=r2.seq, limit=10)
        assert [e.seq for e in after_r2] == [r3.seq, r4.seq]

        # Deterministic replay
        def reducer(state: dict[str, Any], ev: EventRecord) -> dict[str, Any]:
            val = int(state.get("value", 0))
            if ev.kind == "counter.add":
                val += int(ev.payload["delta"])
            elif ev.kind == "counter.mul":
                val *= int(ev.payload["factor"])
            return {"value": val, "last_seq": ev.seq}

        replayed = store.replay("stream-a", reducer, initial={"value": 1})
        assert replayed == {"value": (1 + 3 + 7) * 2, "last_seq": r4.seq}
    finally:
        store.close()

    # Re-open from disk and confirm durability
    reopened = EventStore(db_path)
    try:
        all_events = reopened.query(limit=50)
        assert len(all_events) == 4
    finally:
        reopened.close()


def test_task_engine_full_lifecycle_retry_verify_and_cancel(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime.db"
    ev_store = EventStore(db_path)
    engine = TaskEngine(db_path, event_store=ev_store)
    calls: dict[str, int] = {"fetch": 0, "write": 0}

    def handle_fetch(step: StepSpec, ctx: dict[str, Any]) -> dict[str, Any]:
        del step, ctx
        calls["fetch"] += 1
        return {"items": [1, 2, 3]}

    def handle_write(step: StepSpec, ctx: dict[str, Any]) -> dict[str, Any]:
        del step
        calls["write"] += 1
        if calls["write"] == 1:
            return {"written": 0}  # Will fail verifier on attempt 1
        return {"written": len(ctx["step_results"]["s1"]["items"])}

    def verify_write(step: StepSpec, ctx: dict[str, Any]) -> tuple[bool, str]:
        del step
        written = int(ctx["result"].get("written", 0))
        return (written == 3, f"expected 3 written, got {written}")

    try:
        engine.register_handler("fetch", handle_fetch)
        engine.register_handler("write", handle_write)
        engine.register_verifier("write", verify_write)

        spec = TaskSpec(
            task_id="task-life-1",
            mission_id="mission-alpha",
            goal="Fetch and persist 3 items",
            steps=[
                StepSpec(step_id="s1", action="fetch", side_effect="read_only"),
                StepSpec(step_id="s2", action="write", side_effect="local_write", max_attempts=2),
            ],
            metadata={"source": "unit-test"},
        )
        submitted = engine.submit(spec)
        assert submitted.status == "PENDING"
        assert submitted.to_dict()["task_id"] == "task-life-1"

        final = engine.run_until_done("task-life-1")
        assert final.status == "SUCCEEDED"
        assert calls == {"fetch": 1, "write": 2}
        assert final.steps[0].status == "SUCCEEDED"
        assert final.steps[1].status == "SUCCEEDED"
        assert final.steps[1].attempts == 2
        assert final.steps[1].result == {"written": 3}

        # Cancel flow
        engine.submit(
            TaskSpec(
                task_id="task-cancel-1",
                mission_id="mission-alpha",
                goal="Cancel before running",
                steps=[StepSpec(step_id="s1", action="fetch")],
            )
        )
        cancelled = engine.cancel("task-cancel-1", reason="user_requested")
        assert cancelled.status == "CANCELLED"
        assert cancelled.last_error == "user_requested"

        alpha_tasks = engine.list_tasks(mission_id="mission-alpha")
        assert [t.task_id for t in alpha_tasks] == ["task-life-1", "task-cancel-1"]
        succeeded_only = engine.list_tasks(status="SUCCEEDED")
        assert [t.task_id for t in succeeded_only] == ["task-life-1"]
    finally:
        engine.close()
        ev_store.close()


def test_task_engine_crash_resume_external_write_already_done_zero_duplicates(tmp_path: Path) -> None:
    db_path = tmp_path / "crash_already_done.db"

    # Instance 1 submits task and crashes mid-step on external_write
    eng1 = TaskEngine(db_path)
    try:
        eng1.submit(
            TaskSpec(
                task_id="task-ext-done",
                goal="Submit external order and finalize",
                steps=[
                    StepSpec(
                        step_id="ext_submit",
                        action="submit_order",
                        operation_id="op-order-9001",
                        side_effect="external_write",
                        max_attempts=2,
                    ),
                    StepSpec(
                        step_id="finalize",
                        action="finalize_receipt",
                        side_effect="local_write",
                    ),
                ],
            )
        )
        crashed = eng1.simulate_mid_step_crash("task-ext-done", "ext_submit", crash_status="RUNNING")
        assert crashed.status == "RUNNING"
        assert crashed.steps[0].status == "RUNNING"
    finally:
        eng1.close()

    # Instance 2 resumes from the same SQLite DB
    eng2 = TaskEngine(db_path)
    ext_handler_calls = 0
    finalize_calls = 0
    reconcile_calls = 0

    def handle_submit(step: StepSpec, ctx: dict[str, Any]) -> dict[str, Any]:
        nonlocal ext_handler_calls
        del step, ctx
        ext_handler_calls += 1
        return {"order_id": "op-order-9001"}

    def reconcile_submit(step: StepSpec, ctx: dict[str, Any]) -> ReconcileOutcome:
        nonlocal reconcile_calls
        del ctx
        reconcile_calls += 1
        assert step.operation_id == "op-order-9001"
        return "ALREADY_DONE"

    def handle_finalize(step: StepSpec, ctx: dict[str, Any]) -> dict[str, Any]:
        nonlocal finalize_calls
        del step, ctx
        finalize_calls += 1
        return {"finalized": True}

    try:
        eng2.register_handler("submit_order", handle_submit)
        eng2.register_reconciler("submit_order", reconcile_submit)
        eng2.register_handler("finalize_receipt", handle_finalize)

        resumed = eng2.resume("task-ext-done")
        assert resumed.status == "SUCCEEDED"
        assert reconcile_calls == 1
        assert ext_handler_calls == 0  # 0 duplicate external commits!
        assert finalize_calls == 1
        assert resumed.steps[0].status == "SUCCEEDED"
        assert resumed.steps[0].reconcile_outcome == "ALREADY_DONE"
        assert resumed.steps[1].status == "SUCCEEDED"
    finally:
        eng2.close()


def test_task_engine_crash_resume_external_write_ambiguous_blocks_and_preserves_evidence(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "crash_ambiguous.db"
    events_db = tmp_path / "crash_ambiguous_events.db"

    ev1 = EventStore(events_db)
    eng1 = TaskEngine(db_path, event_store=ev1)
    try:
        eng1.submit(
            TaskSpec(
                task_id="task-ext-ambig",
                goal="External wire transfer",
                steps=[
                    StepSpec(
                        step_id="wire_step",
                        action="wire_transfer",
                        operation_id="op-wire-42",
                        side_effect="external_write",
                        max_attempts=2,
                    )
                ],
            )
        )
        eng1.simulate_mid_step_crash("task-ext-ambig", "wire_step", crash_status="VERIFYING")
    finally:
        eng1.close()
        ev1.close()

    ev2 = EventStore(events_db)
    eng2 = TaskEngine(db_path, event_store=ev2)
    handler_calls = 0

    def handle_wire(step: StepSpec, ctx: dict[str, Any]) -> dict[str, Any]:
        nonlocal handler_calls
        del step, ctx
        handler_calls += 1
        return {"transferred": True}

    try:
        eng2.register_handler("wire_transfer", handle_wire)
        eng2.register_reconciler("wire_transfer", lambda step, ctx: "AMBIGUOUS")

        resumed = eng2.resume("task-ext-ambig")
        assert resumed.status == "BLOCKED"
        assert resumed.steps[0].status == "BLOCKED"
        assert resumed.steps[0].reconcile_outcome == "AMBIGUOUS"
        assert handler_calls == 0

        blocked_events = ev2.query(stream_id="task:task-ext-ambig", kind="step.blocked")
        assert len(blocked_events) == 1
        assert blocked_events[0].payload["operation_id"] == "op-wire-42"
        assert blocked_events[0].payload["reconcile_outcome"] == "AMBIGUOUS"
    finally:
        eng2.close()
        ev2.close()


def test_task_engine_crash_resume_external_write_not_executed_retries_and_succeeds(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "crash_not_executed.db"

    eng1 = TaskEngine(db_path)
    try:
        eng1.submit(
            TaskSpec(
                task_id="task-ext-retry",
                goal="External publish",
                steps=[
                    StepSpec(
                        step_id="pub_step",
                        action="publish_item",
                        operation_id="op-pub-77",
                        side_effect="external_write",
                        max_attempts=2,
                    )
                ],
            )
        )
        eng1.simulate_mid_step_crash("task-ext-retry", "pub_step", crash_status="RUNNING")
    finally:
        eng1.close()

    eng2 = TaskEngine(db_path)
    handler_calls = 0

    def handle_publish(step: StepSpec, ctx: dict[str, Any]) -> dict[str, Any]:
        nonlocal handler_calls
        del ctx
        handler_calls += 1
        return {"published_op": step.operation_id}

    try:
        eng2.register_handler("publish_item", handle_publish)
        eng2.register_reconciler("publish_item", lambda step, ctx: "NOT_EXECUTED")

        resumed = eng2.resume("task-ext-retry")
        assert resumed.status == "SUCCEEDED"
        assert handler_calls == 1
        assert resumed.steps[0].status == "SUCCEEDED"
        assert resumed.steps[0].attempts == 2
        assert resumed.steps[0].reconcile_outcome == "NOT_EXECUTED"
        assert resumed.steps[0].result == {"published_op": "op-pub-77"}
    finally:
        eng2.close()


def test_budget_controller_free_rpd_exhaustion_and_hard_usd_caps(tmp_path: Path) -> None:
    guard_ledger = tmp_path / "cost_guard_spend.json"
    budget_ledger = tmp_path / "budget_ledger.json"

    cfg = CostBudgetConfig(max_session_usd=0.50, max_daily_usd=0.75)
    guard = CostGuard(cfg=cfg, daily_ledger_path=guard_ledger)
    controller = BudgetController(cost_guard=guard, ledger_path=budget_ledger)

    # Confirm default empirical 4-model policies are loaded
    assert controller.policies["gemini-decision-2"].free_rpd_limit == 10_000
    assert controller.policies["gemini-4-live"].free_rpd_limit is None
    assert controller.policies["gemini-embedding-2"].free_rpd_limit == 1_000
    assert controller.policies["gemini-robotics-er-2-preview"].free_rpd_limit == 20

    # Calls 1..20 on gemini-robotics-er-2-preview stay on free tier
    for idx in range(20):
        auth = controller.authorize_call("gemini-robotics-er-2-preview", preferred_tier="free")
        assert auth.allowed is True
        assert auth.recommended_tier == "free"
        assert auth.free_rpd_used == idx
        controller.record_usage("gemini-robotics-er-2-preview", tier_used="free", input_tokens=500)

    # Call 21 auto-switches to paid fallback!
    auth_21 = controller.authorize_call(
        "gemini-robotics-er-2-preview",
        preferred_tier="free",
        estimated_usd=0.10,
    )
    assert auth_21.allowed is True
    assert auth_21.recommended_tier == "paid"
    assert auth_21.free_rpd_used == 20

    # Record paid spend up to session cap ($0.50)
    controller.record_usage("gemini-robotics-er-2-preview", tier_used="paid", cost_usd=0.30)
    controller.record_usage("gemini-robotics-er-2-preview", tier_used="paid", cost_usd=0.20)

    blocked_session = controller.authorize_call(
        "gemini-robotics-er-2-preview",
        preferred_tier="free",
        estimated_usd=0.05,
    )
    assert blocked_session.allowed is False
    assert blocked_session.recommended_tier == "paid"
    assert "Session USD hard cap" in blocked_session.reason

    summary = controller.summary()
    assert summary["session_usd"] == 0.5
    assert summary["daily_usd"] == 0.5
    assert summary["free_rpd_used"]["gemini-robotics-er-2-preview"] == 20
    assert summary["paid_calls"]["gemini-robotics-er-2-preview"] == 2

    # Second session on the same day loads prior daily spend ($0.50) from ledger_path
    # and blocks once daily cap ($0.75) is reached even though session spend is < $0.50!
    guard2 = CostGuard(
        cfg=CostBudgetConfig(max_session_usd=1.00, max_daily_usd=0.75),
        daily_ledger_path=guard_ledger,
    )
    controller2 = BudgetController(cost_guard=guard2, ledger_path=budget_ledger)
    assert controller2.daily_usd == 0.5

    # Paid call of $0.25 reaches daily cap ($0.75)
    controller2.record_usage("gemini-robotics-er-2-preview", tier_used="paid", cost_usd=0.25)
    blocked_daily = controller2.authorize_call(
        "gemini-robotics-er-2-preview",
        preferred_tier="paid",
        estimated_usd=0.05,
    )
    assert blocked_daily.allowed is False
    assert "Daily USD hard cap" in blocked_daily.reason
