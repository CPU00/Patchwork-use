"""Adapter SPI conformance test harness for verifying SkillAdapter implementations."""

from __future__ import annotations

from dataclasses import dataclass, field
import threading
from typing import Any

from ..adapters.base import SkillAdapter
from ..core.gateway import ActionGateway, ActionIntent
from ..core.protocol import ActionResult, ActionSpec, AdapterStatus


@dataclass(slots=True)
class ConformanceCheck:
    """Result of a single conformance check in :func:`run_adapter_conformance`."""

    name: str
    ok: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "detail": self.detail,
        }


@dataclass(slots=True)
class AdapterConformanceReport:
    """Aggregated conformance report across all 6 adapter SPI contract checks."""

    ok: bool
    adapter_name: str
    checks: list[ConformanceCheck] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "adapter_name": self.adapter_name,
            "checks": [chk.to_dict() for chk in self.checks],
        }


def run_adapter_conformance(
    adapter: SkillAdapter,
    *,
    gateway: ActionGateway | None = None,
) -> AdapterConformanceReport:
    """Run all 6 SPI conformance checks against ``adapter`` safely (dry-run only)."""
    checks: list[ConformanceCheck] = []
    raw_name = getattr(adapter, "name", "")
    adapter_name = raw_name.strip() if isinstance(raw_name, str) else ""

    # 1. name_nonempty
    name_ok = isinstance(raw_name, str) and bool(adapter_name)
    checks.append(
        ConformanceCheck(
            name="name_nonempty",
            ok=name_ok,
            detail=f"adapter.name={raw_name!r}" if name_ok else "adapter.name must be a non-empty string",
        )
    )

    # 2. capabilities_and_skills_listed
    listed_caps: list[str] = []
    listed_skills: list[str] = []
    caps_ok = False
    caps_detail = ""
    try:
        listed_caps = list(adapter.capabilities())
        listed_skills = list(adapter.list_skills())
        all_valid = (
            all(isinstance(c, str) and bool(c.strip()) for c in listed_caps)
            and all(isinstance(s, str) and bool(s.strip()) for s in listed_skills)
        )
        nonempty = len(listed_caps) > 0 and len(listed_skills) > 0
        supports_first = bool(listed_caps) and adapter.supports(listed_caps[0])
        rejects_unknown = not adapter.supports("__patchwork_conformance_missing_cap__")
        caps_ok = all_valid and nonempty and supports_first and rejects_unknown
        caps_detail = (
            f"capabilities={len(listed_caps)}, skills={len(listed_skills)}, "
            f"supports_first={supports_first}, rejects_unknown={rejects_unknown}"
        )
    except Exception as exc:  # noqa: BLE001
        caps_detail = f"Exception listing capabilities/skills: {type(exc).__name__}: {exc}"
    checks.append(
        ConformanceCheck(
            name="capabilities_and_skills_listed",
            ok=caps_ok,
            detail=caps_detail,
        )
    )

    # 3. idempotent_stop
    stop_ok = False
    stop_detail = ""
    try:
        s1 = adapter.stop_skill()
        s2 = adapter.stop_skill()
        stop_ok = (
            isinstance(s1, dict)
            and isinstance(s2, dict)
            and bool(s1.get("ok", False))
            and bool(s2.get("ok", False))
        )
        stop_detail = f"stop_1={s1!r}, stop_2={s2!r}"
    except Exception as exc:  # noqa: BLE001
        stop_detail = f"stop_skill raised {type(exc).__name__}: {exc}"
    checks.append(
        ConformanceCheck(
            name="idempotent_stop",
            ok=stop_ok,
            detail=stop_detail,
        )
    )

    # 4. dry_run_safe_execution
    dry_ok = False
    dry_detail = ""
    try:
        att = adapter.attach(dry_run=True)
        att_ok = isinstance(att, dict) and bool(att.get("ok", False))
        send_res = adapter.send_input(ActionSpec(kind="click", params={"x_norm": 500, "y_norm": 500}))
        send_ok = isinstance(send_res, ActionResult) and bool(send_res.dry_run)
        status = adapter.get_status()
        status_ok = isinstance(status, AdapterStatus)
        events = adapter.poll_events()
        logs = adapter.tail_logs(5)
        telemetry_ok = isinstance(events, list) and isinstance(logs, list)
        skill_probe_ok = True
        if listed_skills:
            sres = adapter.run_skill(listed_skills[0], {"dry_run": True})
            skill_probe_ok = isinstance(sres, dict)
        dry_ok = att_ok and send_ok and status_ok and telemetry_ok and skill_probe_ok
        dry_detail = (
            f"attach_ok={att_ok}, send_input_dry_run={send_ok}, "
            f"status_ok={status_ok}, telemetry_ok={telemetry_ok}, skill_probe_ok={skill_probe_ok}"
        )
    except Exception as exc:  # noqa: BLE001
        dry_detail = f"dry_run execution raised {type(exc).__name__}: {exc}"
    checks.append(
        ConformanceCheck(
            name="dry_run_safe_execution",
            ok=dry_ok,
            detail=dry_detail,
        )
    )

    # 5. unknown_skill_error_propagation
    unk_ok = False
    unk_detail = ""
    probe_skill = "__patchwork_unknown_skill_conformance_probe__"
    try:
        unk_res = adapter.run_skill(probe_skill, {})
        if isinstance(unk_res, dict):
            has_ok_false = unk_res.get("ok") is False
            has_reason = bool(str(unk_res.get("reason", "") or unk_res.get("error", "")).strip())
            unk_ok = has_ok_false and has_reason
            unk_detail = (
                f"returned explicit failure ok={unk_res.get('ok')}, reason={unk_res.get('reason')!r}"
                if unk_ok
                else f"silently swallowed unknown skill: {unk_res!r}"
            )
        else:
            unk_detail = f"unexpected non-dict return for unknown skill: {type(unk_res).__name__}"
    except Exception as exc:  # noqa: BLE001
        unk_ok = True
        unk_detail = f"propagated explicit exception {type(exc).__name__}: {exc}"
    checks.append(
        ConformanceCheck(
            name="unknown_skill_error_propagation",
            ok=unk_ok,
            detail=unk_detail,
        )
    )

    # 6. gateway_block_honored
    gw_ok = False
    gw_detail = ""
    try:
        # Never mutate caller's gateway locks/policy history; probe cancel gate on passed gateway
        # and human_lock + taint isolation on an isolated probe gateway.
        called = 0
        target_skill = listed_skills[0] if listed_skills else "probe_skill"

        def _guarded_exec() -> dict[str, Any]:
            nonlocal called
            called += 1
            return dict(adapter.run_skill(target_skill, {"dry_run": True}))

        passed_gw_ok = True
        if gateway is not None:
            cancel_evt = threading.Event()
            cancel_evt.set()
            d_cancel = gateway.dispatch(
                ActionIntent(
                    action_id="conformance_cancel_probe",
                    source="conformance",
                    capability=f"skill.{target_skill}",
                    target=target_skill,
                    dry_run=True,
                    cancel_event=cancel_evt,
                ),
                _guarded_exec,
            )
            passed_gw_ok = (not d_cancel.ok) and (not d_cancel.executed) and (d_cancel.execution_mode == "blocked")

        probe_gw = ActionGateway(dry_run=True)
        probe_gw.lease_manager.force_human_takeover("conformance_probe")
        d_human = probe_gw.dispatch(
            ActionIntent(
                action_id="conformance_human_probe",
                source="conformance",
                capability=f"skill.{target_skill}",
                target=target_skill,
                dry_run=True,
            ),
            _guarded_exec,
        )
        probe_gw.lease_manager.resume_from_human()
        d_taint = probe_gw.dispatch(
            ActionIntent(
                action_id="conformance_taint_probe",
                source="conformance",
                capability=f"skill.{target_skill}",
                target=target_skill,
                trust_level="untrusted_web",
                side_effect="external_write",
                dry_run=True,
            ),
            _guarded_exec,
        )
        gw_ok = (
            passed_gw_ok
            and (not d_human.ok)
            and (not d_human.executed)
            and d_human.execution_mode == "blocked"
            and (not d_taint.ok)
            and (not d_taint.executed)
            and d_taint.execution_mode == "blocked"
            and called == 0
        )
        gw_detail = (
            f"passed_gw_ok={passed_gw_ok}, human_blocked={d_human.blocked_reason}, "
            f"taint_blocked={d_taint.blocked_reason}, adapter_invocations={called}"
        )
    except Exception as exc:  # noqa: BLE001
        gw_detail = f"gateway_block_honored probe raised {type(exc).__name__}: {exc}"
    checks.append(
        ConformanceCheck(
            name="gateway_block_honored",
            ok=gw_ok,
            detail=gw_detail,
        )
    )

    overall_ok = all(chk.ok for chk in checks)
    return AdapterConformanceReport(
        ok=overall_ok,
        adapter_name=adapter_name or type(adapter).__name__,
        checks=checks,
    )


__all__ = [
    "AdapterConformanceReport",
    "ConformanceCheck",
    "run_adapter_conformance",
]
