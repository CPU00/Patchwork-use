"""External coding-agent delegation packet builder and strict verdict parser."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import time
from typing import Any, Literal, cast
import uuid

from ..core.protocol import RepairVerdict
from ..core.repair_bridge import RepairBridge

VerdictDecision = Literal["REPAIRED_RETEST", "CLIENT_ONLY_IGNORE", "NEEDS_HUMAN"]
VALID_VERDICT_DECISIONS: frozenset[str] = frozenset(
    {"REPAIRED_RETEST", "CLIENT_ONLY_IGNORE", "NEEDS_HUMAN"}
)


@dataclass(slots=True)
class DelegationPacket:
    """Structured handoff payload linking an incident bundle to a coding agent."""

    delegation_id: str
    incident_id: str
    bundle_path: str
    summary: str
    suggested_files: list[str]
    created_at_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "delegation_id": self.delegation_id,
            "incident_id": self.incident_id,
            "bundle_path": self.bundle_path,
            "summary": self.summary,
            "suggested_files": list(self.suggested_files),
            "created_at_ms": self.created_at_ms,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DelegationPacket:
        suggested = raw.get("suggested_files")
        files = [str(item) for item in suggested] if isinstance(suggested, list) else []
        return cls(
            delegation_id=str(raw.get("delegation_id", "")),
            incident_id=str(raw.get("incident_id", "")),
            bundle_path=str(raw.get("bundle_path", "")),
            summary=str(raw.get("summary", "")),
            suggested_files=files,
            created_at_ms=int(raw.get("created_at_ms", 0)),
        )


class CodingAgentDelegate:
    """Prepares incident delegation packets, invokes CLI repair workers, and validates verdicts."""

    def prepare_delegation(
        self,
        bundle_path: Path,
        *,
        suggested_files: list[str] | None = None,
    ) -> DelegationPacket:
        """Read ``incident_bundle.v2.json`` and write ``delegation_packet.json`` beside it."""
        resolved = Path(bundle_path)
        if resolved.is_dir():
            resolved = resolved / "incident_bundle.v2.json"
        if not resolved.is_file():
            raise FileNotFoundError(f"Incident bundle not found: {resolved}")

        raw_bundle = json.loads(resolved.read_text(encoding="utf-8"))
        if not isinstance(raw_bundle, dict):
            raise ValueError(f"Incident bundle must be a JSON object: {resolved}")

        incident_id = str(raw_bundle.get("incident_id") or resolved.parent.name)
        trigger_source = str(raw_bundle.get("trigger_source", "unknown"))
        mode_before = str(raw_bundle.get("mode_before_incident", "unknown"))

        visual_ctx = raw_bundle.get("visual_context")
        symptom = ""
        expected = ""
        if isinstance(visual_ctx, dict):
            symptom = str(visual_ctx.get("gemini_symptom", ""))
            expected = str(visual_ctx.get("gemini_expected", ""))

        server_ctx = raw_bundle.get("server_context")
        server_errors: list[str] = []
        if isinstance(server_ctx, dict) and isinstance(server_ctx.get("server_error_lines"), list):
            server_errors = [str(x) for x in server_ctx["server_error_lines"][-3:]]

        obs_ctx = raw_bundle.get("obs_client_context")
        obs_exceptions: list[str] = []
        if isinstance(obs_ctx, dict) and isinstance(obs_ctx.get("obs_exception_lines"), list):
            obs_exceptions = [str(x) for x in obs_ctx["obs_exception_lines"][-3:]]

        summary_parts: list[str] = [
            f"Incident {incident_id} (trigger={trigger_source}, mode={mode_before})",
        ]
        if symptom:
            summary_parts.append(f"symptom: {symptom}")
        if expected:
            summary_parts.append(f"expected: {expected}")
        if server_errors:
            summary_parts.append(f"server_errors: {len(server_errors)}")
        if obs_exceptions:
            summary_parts.append(f"obs_exceptions: {len(obs_exceptions)}")
        summary = " | ".join(summary_parts)

        created_at_ms = int(time.time() * 1000)
        delegation_id = f"del_{incident_id}_{uuid.uuid4().hex[:8]}"
        packet = DelegationPacket(
            delegation_id=delegation_id,
            incident_id=incident_id,
            bundle_path=str(resolved.resolve()),
            summary=summary,
            suggested_files=[str(f) for f in (suggested_files or [])],
            created_at_ms=created_at_ms,
        )

        handoff_path = resolved.parent / "delegation_packet.json"
        handoff_payload: dict[str, Any] = {
            **packet.to_dict(),
            "verdict_expected_path": str((resolved.parent / "repair_verdict.json").resolve()),
            "allowed_decisions": sorted(VALID_VERDICT_DECISIONS),
            "trigger_source": trigger_source,
            "mode_before_incident": mode_before,
            "server_error_preview": server_errors,
            "obs_exception_preview": obs_exceptions,
        }
        handoff_path.write_text(
            json.dumps(handoff_payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        return packet

    def invoke_cli_worker(
        self,
        packet: DelegationPacket,
        command: list[str],
        *,
        timeout_s: float = 60.0,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """Invoke an external CLI worker with ``PATCHWORK_DELEGATION_PATH`` (fail-closed dry-run)."""
        if not command:
            return {
                "ok": False,
                "dry_run": bool(dry_run),
                "executed": False,
                "delegation_id": packet.delegation_id,
                "incident_id": packet.incident_id,
                "error": "EMPTY_WORKER_COMMAND",
                "verdict": None,
            }

        bundle_file = Path(packet.bundle_path)
        delegation_path = bundle_file.parent / "delegation_packet.json"
        if not delegation_path.is_file() and bundle_file.parent.exists():
            delegation_path.write_text(
                json.dumps(packet.to_dict(), indent=2, ensure_ascii=False),
                encoding="utf-8",
            )

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "executed": False,
                "delegation_id": packet.delegation_id,
                "incident_id": packet.incident_id,
                "delegation_path": str(delegation_path),
                "command": list(command),
                "verdict": None,
            }

        env = dict(os.environ)
        env["PATCHWORK_DELEGATION_PATH"] = str(delegation_path)
        env["PATCHWORK_INCIDENT_ID"] = packet.incident_id
        env["PATCHWORK_BUNDLE_PATH"] = packet.bundle_path

        try:
            proc = subprocess.run(
                list(command),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=max(1.0, float(timeout_s)),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "dry_run": False,
                "executed": True,
                "delegation_id": packet.delegation_id,
                "incident_id": packet.incident_id,
                "delegation_path": str(delegation_path),
                "error": f"WORKER_TIMEOUT:{timeout_s}s",
                "verdict": None,
            }
        except OSError as exc:
            return {
                "ok": False,
                "dry_run": False,
                "executed": False,
                "delegation_id": packet.delegation_id,
                "incident_id": packet.incident_id,
                "delegation_path": str(delegation_path),
                "error": f"WORKER_SPAWN_ERROR:{type(exc).__name__}:{exc}",
                "verdict": None,
            }

        stdout_text = proc.stdout.strip()
        verdict_ok = False
        verdict_obj: RepairVerdict | None = None
        parse_err = ""

        if stdout_text:
            verdict_ok, verdict_obj, parse_err = self.parse_verdict(
                stdout_text,
                expected_incident_id=packet.incident_id,
            )

        if not verdict_ok:
            disk_verdict = RepairBridge.read_verdict(bundle_file.parent)
            if disk_verdict is not None:
                verdict_ok, verdict_obj, parse_err = self.parse_verdict(
                    {
                        "incident_id": disk_verdict.incident_id,
                        "decision": disk_verdict.decision,
                        "note": disk_verdict.note,
                        "patch_files": list(disk_verdict.patch_files),
                    },
                    expected_incident_id=packet.incident_id,
                )

        verdict_dict: dict[str, Any] | None = None
        if verdict_ok and verdict_obj is not None:
            verdict_dict = {
                "incident_id": verdict_obj.incident_id,
                "decision": verdict_obj.decision,
                "note": verdict_obj.note,
                "patch_files": list(verdict_obj.patch_files),
            }

        overall_ok = proc.returncode == 0 and verdict_ok
        error_msg = ""
        if not overall_ok:
            if proc.returncode != 0:
                error_msg = f"WORKER_EXIT_{proc.returncode}"
                if parse_err:
                    error_msg = f"{error_msg}: {parse_err}"
            else:
                error_msg = parse_err or "MISSING_VERDICT"

        return {
            "ok": overall_ok,
            "dry_run": False,
            "executed": True,
            "returncode": proc.returncode,
            "delegation_id": packet.delegation_id,
            "incident_id": packet.incident_id,
            "delegation_path": str(delegation_path),
            "verdict": verdict_dict,
            "error": error_msg,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }

    @staticmethod
    def parse_verdict(
        raw: dict[str, Any] | str,
        expected_incident_id: str,
    ) -> tuple[bool, RepairVerdict | None, str]:
        """Strictly validate a verdict payload against ``expected_incident_id`` and allowed decisions."""
        if not expected_incident_id or not isinstance(expected_incident_id, str):
            return False, None, "INVALID_EXPECTED_INCIDENT_ID"

        data: Any
        if isinstance(raw, str):
            stripped = raw.strip()
            if not stripped:
                return False, None, "EMPTY_VERDICT_TEXT"
            try:
                data = json.loads(stripped)
            except json.JSONDecodeError as exc:
                return False, None, f"INVALID_VERDICT_JSON:{exc.msg}"
        elif isinstance(raw, dict):
            data = raw
        else:
            return False, None, "VERDICT_MUST_BE_DICT_OR_JSON_STRING"

        if not isinstance(data, dict):
            return False, None, "VERDICT_PAYLOAD_MUST_BE_OBJECT"

        raw_inc = data.get("incident_id")
        if not isinstance(raw_inc, str) or raw_inc != expected_incident_id:
            return (
                False,
                None,
                f"INCIDENT_ID_MISMATCH:expected={expected_incident_id!r},got={raw_inc!r}",
            )

        raw_decision = data.get("decision")
        if not isinstance(raw_decision, str) or raw_decision not in VALID_VERDICT_DECISIONS:
            return (
                False,
                None,
                f"INVALID_DECISION:got={raw_decision!r},allowed={sorted(VALID_VERDICT_DECISIONS)}",
            )
        decision = cast(VerdictDecision, raw_decision)

        raw_note = data.get("note", "")
        note = raw_note if isinstance(raw_note, str) else str(raw_note)

        raw_files = data.get("patch_files", [])
        if raw_files is None:
            patch_files: list[str] = []
        elif isinstance(raw_files, list) and all(isinstance(item, str) for item in raw_files):
            patch_files = list(raw_files)
        else:
            return False, None, "INVALID_PATCH_FILES:must_be_list_of_strings"

        return (
            True,
            RepairVerdict(
                incident_id=raw_inc,
                decision=decision,
                note=note,
                patch_files=patch_files,
            ),
            "",
        )


__all__ = [
    "CodingAgentDelegate",
    "DelegationPacket",
    "VALID_VERDICT_DECISIONS",
    "VerdictDecision",
]
