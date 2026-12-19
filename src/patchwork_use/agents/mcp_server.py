"""Zero-external-dependency JSON-RPC 2.0 stdio MCP server for ``patchwork-use``."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any, TextIO, cast
import uuid

from ..adapters.base import SkillAdapter
from ..adapters.win32_desktop import Win32DesktopAdapter
from ..capabilities.registry import CapabilityRegistry
from ..core.config import default_work_home
from ..core.gateway import ActionGateway
from ..core.intent_factory import VALID_SIDE_EFFECTS, VALID_TRUST_LEVELS, build_authorized_intent
from ..core.policy import TrustLevel
from ..core.protocol import ActionSpec, RepairVerdict
from ..core.repair_bridge import RepairBridge
from ..runtime.cross_process_lease import CrossProcessLeaseStore
from ..runtime.default_handlers import bind_default_task_handlers
from ..runtime.facade import execute_catalog_skill, invoke_skill_provider_compat
from ..runtime.task_engine import SideEffectKind, StepSpec, TaskEngine, TaskSpec, TaskStatus
from ..skills.compiler import SkillRegistry
from ..skills.schema import VerifiedSkill
from ..skills.verifier import OutcomeVerifier
from .delegation import CodingAgentDelegate

_LOGGER = logging.getLogger(__name__)
_SAFE_ERROR_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]*(?::[A-Za-z0-9_.-]+)?$")

MCP_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_MCP_PROTOCOL_VERSIONS: tuple[str, ...] = (
    "2024-11-05",
    "2025-03-26",
    "2025-06-18",
    "2025-11-25",
)

try:
    from .. import __version__ as _PKG_VERSION
except Exception:  # noqa: BLE001
    _PKG_VERSION = "0.1.5"

SERVER_VERSION: str = str(_PKG_VERSION)

TOOL_NAME_ALIASES: dict[str, str] = {
    "computer.observe": "computer_observe",
    "computer.inspect": "computer_inspect",
    "computer.execute": "computer_execute",
    "task.submit": "task_submit",
    "task.status": "task_status",
    "task.resume": "task_resume",
    "task.cancel": "task_cancel",
    "skill.list": "skill_list",
    "skill.run": "skill_run",
    "incident.inspect": "incident_inspect",
    "policy.inspect": "policy_inspect",
}


def default_skills_catalog_dir() -> Path:
    """Locate the bundled ``skills_catalog/`` directory when present."""
    repo_candidate = Path(__file__).resolve().parents[3] / "skills_catalog"
    if repo_candidate.is_dir():
        return repo_candidate
    return Path.cwd() / "skills_catalog"


class _DefaultCatalogSkillProvider:
    """Read-only bundled ``skills_catalog/`` provider backed by :class:`SkillRegistry`."""

    def __init__(
        self,
        catalog_dir: Path,
        registry_dir: Path,
        adapter: SkillAdapter,
        gateway: ActionGateway,
        capability_registry: CapabilityRegistry | None = None,
    ) -> None:
        self.catalog_dir = catalog_dir
        self.adapter = adapter
        self.gateway = gateway
        self.capability_registry: CapabilityRegistry = (
            capability_registry if capability_registry is not None else CapabilityRegistry()
        )
        self.verifier = OutcomeVerifier()
        self.registry = SkillRegistry(registry_dir)
        self.registry.load_catalog_dir(catalog_dir)

    def _serialize_skill(self, skill: VerifiedSkill) -> dict[str, Any]:
        data = skill.to_dict()
        data["source"] = "skills_catalog"
        return data

    def list_skills(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for skill in self.registry.list_skills():
            seen.add(skill.skill_id)
            items.append(self._serialize_skill(skill))
        for name in self.adapter.list_skills():
            if name not in seen:
                seen.add(name)
                items.append(
                    {
                        "skill_id": name,
                        "name": name,
                        "adapter": self.adapter.name,
                        "source": "builtin_adapter",
                    }
                )
        return items

    def search_skills(self, query: str) -> list[dict[str, Any]]:
        q = query.strip()
        if not q:
            return self.list_skills()
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for skill in self.registry.search(q):
            seen.add(skill.skill_id)
            items.append(self._serialize_skill(skill))
        needle = q.casefold()
        for name in self.adapter.list_skills():
            if name not in seen and needle in name.casefold():
                seen.add(name)
                items.append(
                    {
                        "skill_id": name,
                        "name": name,
                        "adapter": self.adapter.name,
                        "source": "builtin_adapter",
                    }
                )
        return items

    def run_skill(
        self,
        skill_id: str,
        params: dict[str, Any],
        *,
        dry_run: bool | None = None,
        trust_level: TrustLevel = "system",
        approval_token: str | None = None,
        context_texts: Sequence[str] = (),
        lease_id: str | None = None,
        lease_epoch: int | None = None,
    ) -> dict[str, Any]:
        skill = self.registry.get(skill_id)
        return execute_catalog_skill(
            skill=skill,
            skill_id=skill_id,
            params=params,
            adapter=self.adapter,
            gateway=self.gateway,
            capability_registry=self.capability_registry,
            verifier=self.verifier,
            dry_run=dry_run,
            trust_level=trust_level,
            approval_token=approval_token,
            context_texts=context_texts,
            lease_id=lease_id,
            lease_epoch=lease_epoch,
        )

_ALLOWED_EXECUTE_ACTIONS: frozenset[str] = frozenset(
    {"click", "key", "drag", "scroll", "type_text", "key_chord"}
)
_VALID_SIDE_EFFECTS: frozenset[str] = frozenset({"read_only", "local_write", "external_write"})
_VALID_TASK_STATUSES: frozenset[str] = frozenset(
    {
        "PENDING",
        "RUNNING",
        "WAITING",
        "VERIFYING",
        "RETRYING",
        "BLOCKED",
        "RECOVERING",
        "SUCCEEDED",
        "FAILED",
        "CANCELLED",
    }
)


@dataclass(slots=True)
class McpToolSpec:
    """JSON Schema declaration for an MCP tool exposed by :class:`PatchworkMcpServer`."""

    name: str
    description: str
    input_schema: dict[str, Any]
    annotations: dict[str, bool] = field(default_factory=dict)

    def to_mcp_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }
        if self.annotations:
            out["annotations"] = dict(self.annotations)
        return out


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": int(code), "message": str(message)}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _serialize_verdict(verdict: RepairVerdict | None) -> dict[str, Any] | None:
    if verdict is None:
        return None
    return {
        "incident_id": verdict.incident_id,
        "decision": verdict.decision,
        "note": verdict.note,
        "patch_files": list(verdict.patch_files),
    }


def _normalize_skill_item(item: Any) -> dict[str, Any]:
    if isinstance(item, str):
        return {"skill_id": item, "name": item}
    if isinstance(item, dict):
        sid = str(item.get("skill_id") or item.get("id") or item.get("name") or "")
        out = dict(item)
        if sid and "skill_id" not in out:
            out["skill_id"] = sid
        return out
    to_dict = getattr(item, "to_dict", None)
    if callable(to_dict):
        raw = to_dict()
        if isinstance(raw, dict):
            return dict(raw)
    sid = str(getattr(item, "skill_id", None) or getattr(item, "name", None) or item)
    return {"skill_id": sid, "name": str(getattr(item, "name", sid))}


def _parse_norm_box(raw: Any, field_name: str) -> tuple[int, int, int, int] | None:
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        raise ValueError(f"INVALID_{field_name.upper()}:expected_4_ints")
    return (int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))


def _parse_context_texts(raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ValueError("INVALID_CONTEXT_TEXTS:expected_string_array")
    return [str(item) for item in raw]


class PatchworkMcpServer:
    """In-memory and stdio JSON-RPC 2.0 MCP server wrapping gateway, tasks, skills, and incidents."""

    def __init__(
        self,
        gateway: ActionGateway | None = None,
        task_engine: TaskEngine | None = None,
        adapter: SkillAdapter | None = None,
        skill_provider: Any = None,
        incident_root: Path | None = None,
        dry_run: bool = True,
        *,
        server_name: str = "patchwork-use",
        server_version: str = SERVER_VERSION,
        register_default_handlers: bool = True,
        cross_process_lease: CrossProcessLeaseStore | None = None,
        capability_registry: CapabilityRegistry | None = None,
        dry_run_artifacts_root: Path | None = None,
        task_db_path: Path | str | None = None,
    ) -> None:
        self.dry_run: bool = bool(dry_run)
        self._owns_cross_process_lease: bool = False
        self.cross_process_lease: CrossProcessLeaseStore | None = cross_process_lease
        self.capability_registry: CapabilityRegistry = (
            capability_registry if capability_registry is not None else CapabilityRegistry()
        )
        if gateway is not None:
            self.gateway: ActionGateway = gateway
            if self.cross_process_lease is not None and self.gateway.cross_process_lease is None:
                self.gateway.cross_process_lease = self.cross_process_lease
        else:
            self.gateway = ActionGateway(
                dry_run=self.dry_run,
                cross_process_lease=self.cross_process_lease,
            )
        self.incident_root: Path = (
            Path(incident_root)
            if incident_root is not None
            else Path(tempfile.gettempdir()) / "patchwork_use" / "incidents"
        )
        self._owns_task_engine: bool = task_engine is None
        if task_engine is not None:
            self.task_engine: TaskEngine = task_engine
        else:
            if task_db_path is not None:
                resolved_db: Path | str = Path(task_db_path)
            elif incident_root is not None:
                resolved_db = self.incident_root.parent / "tasks.db"
            else:
                resolved_db = default_work_home() / "tasks.db"
            self.task_engine = TaskEngine(resolved_db)
        self.adapter: SkillAdapter = (
            adapter if adapter is not None else Win32DesktopAdapter(dry_run=self.dry_run)
        )
        if skill_provider is not None:
            self.skill_provider: Any = skill_provider
        else:
            catalog_dir = default_skills_catalog_dir()
            if catalog_dir.is_dir():
                registry_dir = self.incident_root.parent / "skills_registry"
                self.skill_provider = _DefaultCatalogSkillProvider(
                    catalog_dir=catalog_dir,
                    registry_dir=registry_dir,
                    adapter=self.adapter,
                    gateway=self.gateway,
                    capability_registry=self.capability_registry,
                )
            else:
                self.skill_provider = None
        if register_default_handlers:
            bind_default_task_handlers(
                self.task_engine,
                self.gateway,
                adapter=self.adapter,
                skill_provider=self.skill_provider,
                dry_run=self.dry_run,
                dry_run_artifacts_root=dry_run_artifacts_root,
                overwrite=False,
            )
        self.server_name: str = server_name
        self.server_version: str = server_version
        self._tools: list[McpToolSpec] = self._build_tool_specs()
        self._tool_map: dict[str, McpToolSpec] = {t.name: t for t in self._tools}

    def close(self) -> None:
        """Close owned runtime resources."""
        if self._owns_task_engine:
            self.task_engine.close()
        if self._owns_cross_process_lease and self.cross_process_lease is not None:
            self.cross_process_lease.close()

    def __enter__(self) -> PatchworkMcpServer:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def tool_specs(self) -> list[McpToolSpec]:
        """Return the ordered list of all 11 canonical MCP tool specifications."""
        return list(self._tools)

    @staticmethod
    def _build_tool_specs() -> list[McpToolSpec]:
        trust_level_schema: dict[str, Any] = {
            "type": "string",
            "enum": sorted(VALID_TRUST_LEVELS),
        }
        policy_side_effect_schema: dict[str, Any] = {
            "type": "string",
            "enum": sorted(VALID_SIDE_EFFECTS),
        }
        norm_box_schema: dict[str, Any] = {
            "type": "array",
            "items": {"type": "integer"},
            "minItems": 4,
            "maxItems": 4,
        }
        return [
            McpToolSpec(
                name="computer_observe",
                description="Return the current WorldState snapshot and active SkillAdapter status.",
                input_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                annotations={
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "openWorldHint": False,
                },
            ),
            McpToolSpec(
                name="computer_inspect",
                description="Capture active window frame/SoM boxes from adapter and recent gateway events.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "max_events": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 200,
                            "default": 20,
                        },
                    },
                    "additionalProperties": False,
                },
                annotations={
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "openWorldHint": False,
                },
            ),
            McpToolSpec(
                name="computer_execute",
                description=(
                    "Execute a desktop input action strictly gated through ActionGateway "
                    "(respecting SecurityPolicyEngine, dry_run, ControlLease, CancelToken, and expected_hwnd)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["click", "key", "drag", "scroll", "type_text", "key_chord"],
                        },
                        "params": {"type": "object", "default": {}},
                        "target": {"type": "string", "default": ""},
                        "action_id": {"type": "string"},
                        "lease_id": {"type": "string"},
                        "lease_epoch": {"type": "integer"},
                        "expected_hwnd": {"type": "integer"},
                        "observed_revision": {"type": "integer"},
                        "max_revision_skew": {"type": "integer"},
                        "deadline_ms": {"type": "number"},
                        "dry_run": {"type": "boolean"},
                        "trust_level": trust_level_schema,
                        "side_effect": policy_side_effect_schema,
                        "approval_token": {"type": "string"},
                        "context_texts": {"type": "array", "items": {"type": "string"}},
                        "structured_box_norm": norm_box_schema,
                        "visual_box_norm": norm_box_schema,
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
                annotations={
                    "readOnlyHint": False,
                    "destructiveHint": True,
                    "openWorldHint": True,
                },
            ),
            McpToolSpec(
                name="task_submit",
                description="Submit a durable TaskSpec to the SQLite WAL TaskEngine.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string"},
                        "goal": {"type": "string"},
                        "mission_id": {"type": "string", "default": "default"},
                        "steps": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "step_id": {"type": "string"},
                                    "action": {"type": "string"},
                                    "params": {"type": "object"},
                                    "operation_id": {"type": "string"},
                                    "side_effect": {
                                        "type": "string",
                                        "enum": ["read_only", "local_write", "external_write"],
                                    },
                                    "preconditions": {"type": "array", "items": {"type": "string"}},
                                    "postconditions": {"type": "array", "items": {"type": "string"}},
                                    "max_attempts": {"type": "integer", "minimum": 1},
                                    "reconcile_before_retry": {"type": "boolean"},
                                },
                                "required": ["step_id", "action"],
                            },
                            "default": [],
                        },
                        "metadata": {"type": "object", "default": {}},
                        "run_now": {"type": "boolean", "default": False},
                    },
                    "required": ["goal"],
                    "additionalProperties": False,
                },
                annotations={
                    "readOnlyHint": False,
                    "destructiveHint": True,
                    "openWorldHint": True,
                },
            ),
            McpToolSpec(
                name="task_status",
                description="Query a single task by task_id or list tasks from TaskEngine.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string"},
                        "status": {"type": "string"},
                        "mission_id": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
                annotations={
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "openWorldHint": False,
                },
            ),
            McpToolSpec(
                name="task_resume",
                description="Resume execution of a persisted task in TaskEngine.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string"},
                        "max_ticks": {"type": "integer", "minimum": 1, "default": 100},
                    },
                    "required": ["task_id"],
                    "additionalProperties": False,
                },
                annotations={
                    "readOnlyHint": False,
                    "destructiveHint": True,
                    "openWorldHint": True,
                },
            ),
            McpToolSpec(
                name="task_cancel",
                description=(
                    "Cancel a task in TaskEngine and revoke task-scoped leases "
                    "in ActionGateway.lease_manager."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string"},
                        "reason": {"type": "string", "default": "CANCELLED_VIA_MCP"},
                    },
                    "required": ["task_id"],
                    "additionalProperties": False,
                },
                annotations={
                    "readOnlyHint": False,
                    "destructiveHint": False,
                    "openWorldHint": False,
                },
            ),
            McpToolSpec(
                name="skill_list",
                description="List or search available skills via skill_provider or adapter.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "default": ""},
                    },
                    "additionalProperties": False,
                },
                annotations={
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "openWorldHint": False,
                },
            ),
            McpToolSpec(
                name="skill_run",
                description="Run a skill with optional params, gated through ActionGateway and SecurityPolicyEngine.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "skill_id": {"type": "string"},
                        "params": {"type": "object", "default": {}},
                        "action_id": {"type": "string"},
                        "lease_id": {"type": "string"},
                        "lease_epoch": {"type": "integer"},
                        "expected_hwnd": {"type": "integer"},
                        "dry_run": {"type": "boolean"},
                        "trust_level": trust_level_schema,
                        "side_effect": policy_side_effect_schema,
                        "approval_token": {"type": "string"},
                        "context_texts": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["skill_id"],
                    "additionalProperties": False,
                },
                annotations={
                    "readOnlyHint": False,
                    "destructiveHint": True,
                    "openWorldHint": True,
                },
            ),
            McpToolSpec(
                name="incident_inspect",
                description=(
                    "Inspect incident_bundle.v2.json under incident_root, list latest bundles, "
                    "or validate and write a RepairVerdict via RepairBridge."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "incident_id": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
                        "verdict": {
                            "type": "object",
                            "properties": {
                                "incident_id": {"type": "string"},
                                "decision": {
                                    "type": "string",
                                    "enum": [
                                        "REPAIRED_RETEST",
                                        "CLIENT_ONLY_IGNORE",
                                        "NEEDS_HUMAN",
                                    ],
                                },
                                "note": {"type": "string"},
                                "patch_files": {"type": "array", "items": {"type": "string"}},
                            },
                            "required": ["decision"],
                        },
                    },
                    "additionalProperties": False,
                },
                annotations={
                    "readOnlyHint": False,
                    "destructiveHint": False,
                    "openWorldHint": False,
                },
            ),
            McpToolSpec(
                name="policy_inspect",
                description="Inspect active SecurityPolicyEngine rules, approval requirements, and recent violations.",
                input_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                annotations={
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "openWorldHint": False,
                },
            ),
        ]

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 message dict; returns response dict or ``None`` for notifications."""
        if not isinstance(msg, dict):
            return _jsonrpc_error(None, -32600, "Invalid Request: message must be an object")

        is_notification = "id" not in msg
        req_id = msg.get("id")
        method = msg.get("method")
        if not isinstance(method, str) or not method:
            if is_notification:
                return None
            return _jsonrpc_error(req_id, -32600, "Invalid Request: missing string method")

        params = msg.get("params")
        if params is None:
            params_dict: dict[str, Any] = {}
        elif isinstance(params, dict):
            params_dict = params
        else:
            if is_notification:
                return None
            return _jsonrpc_error(req_id, -32602, "Invalid params: expected object")

        if is_notification:
            if method == "notifications/cancelled":
                cancelled_id = params_dict.get("requestId")
                if cancelled_id is not None:
                    self.gateway.cancel_call(str(cancelled_id))
            return None

        if method == "initialize":
            req_proto = params_dict.get("protocolVersion")
            negotiated_proto = (
                req_proto
                if isinstance(req_proto, str) and req_proto in SUPPORTED_MCP_PROTOCOL_VERSIONS
                else MCP_PROTOCOL_VERSION
            )
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": negotiated_proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": self.server_name,
                        "version": self.server_version,
                    },
                },
            )

        if method == "ping":
            return _jsonrpc_result(req_id, {})

        if method == "resources/list":
            return _jsonrpc_result(req_id, {"resources": []})

        if method == "prompts/list":
            return _jsonrpc_result(req_id, {"prompts": []})

        if method == "tools/list":
            return _jsonrpc_result(
                req_id,
                {"tools": [spec.to_mcp_dict() for spec in self._tools]},
            )

        if method == "tools/call":
            tool_name = params_dict.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                return _jsonrpc_error(req_id, -32602, "Invalid params: missing tool name")
            canonical_name = TOOL_NAME_ALIASES.get(tool_name, tool_name)
            if canonical_name not in self._tool_map:
                return _jsonrpc_error(req_id, -32602, f"Unknown tool: {tool_name}")

            raw_args = params_dict.get("arguments")
            if raw_args is None:
                tool_args: dict[str, Any] = {}
            elif isinstance(raw_args, dict):
                tool_args = raw_args
            else:
                return _jsonrpc_error(req_id, -32602, "Invalid params: arguments must be an object")

            payload, is_error = self._dispatch_tool(canonical_name, tool_args)
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                    "structuredContent": payload,
                    "isError": is_error,
                },
            )

        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    def serve_stdio(
        self,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
    ) -> int:
        """Read newline-delimited JSON-RPC 2.0 frames from ``stdin`` and write responses to ``stdout``."""
        in_stream = stdin if stdin is not None else sys.stdin
        out_stream = stdout if stdout is not None else sys.stdout
        if stdin is None:
            reconf_in = getattr(in_stream, "reconfigure", None)
            if callable(reconf_in):
                try:
                    reconf_in(encoding="utf-8", errors="replace")
                except (AttributeError, OSError, ValueError):
                    pass
        if stdout is None:
            reconf_out = getattr(out_stream, "reconfigure", None)
            if callable(reconf_out):
                try:
                    reconf_out(encoding="utf-8", errors="replace")
                except (AttributeError, OSError, ValueError):
                    pass
        handled = 0

        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError as exc:
                err_resp = _jsonrpc_error(None, -32700, f"Parse error: {exc.msg}")
                out_stream.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
                out_stream.flush()
                continue

            resp = self.handle_message(parsed)
            handled += 1
            if resp is not None:
                out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
                out_stream.flush()

        return handled

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        canonical_name = TOOL_NAME_ALIASES.get(name, name)
        try:
            if canonical_name == "computer_observe":
                return self._tool_computer_observe()
            if canonical_name == "computer_inspect":
                return self._tool_computer_inspect(args)
            if canonical_name == "computer_execute":
                return self._tool_computer_execute(args)
            if canonical_name == "task_submit":
                return self._tool_task_submit(args)
            if canonical_name == "task_status":
                return self._tool_task_status(args)
            if canonical_name == "task_resume":
                return self._tool_task_resume(args)
            if canonical_name == "task_cancel":
                return self._tool_task_cancel(args)
            if canonical_name == "skill_list":
                return self._tool_skill_list(args)
            if canonical_name == "skill_run":
                return self._tool_skill_run(args)
            if canonical_name == "incident_inspect":
                return self._tool_incident_inspect(args)
            if canonical_name == "policy_inspect":
                return self._tool_policy_inspect()
            return {"ok": False, "error": f"UNKNOWN_TOOL:{name}"}, True
        except ValueError as exc:
            err_code = str(exc).strip()
            if _SAFE_ERROR_CODE_RE.fullmatch(err_code):
                return {"ok": False, "error": err_code}, True
            _LOGGER.warning("MCP tool %s argument error", canonical_name, exc_info=True)
            return {
                "ok": False,
                "error": "INVALID_ARGUMENTS",
                "message": "Invalid tool arguments.",
            }, True
        except Exception:  # noqa: BLE001
            _LOGGER.exception("MCP tool %s failed", canonical_name)
            return {
                "ok": False,
                "error": "INTERNAL_ERROR",
                "message": "Tool execution failed due to an internal error.",
            }, True

    def _tool_policy_inspect(self) -> tuple[dict[str, Any], bool]:
        return {
            "ok": True,
            "dry_run": self.dry_run,
            "policy": self.gateway.policy_engine.status_summary(),
        }, False

    def _tool_computer_observe(self) -> tuple[dict[str, Any], bool]:
        status = self.adapter.get_status()
        adapter_dict = {
            "adapter": status.adapter,
            "state": status.state,
            "active_task": status.active_task,
            "last_node": status.last_node,
            "last_5_nodes": list(status.last_5_nodes),
            "supports_background": status.supports_background,
            "pid": status.pid,
        }
        payload = {
            "ok": True,
            "world_state": self.gateway.world_state.to_dict(),
            "adapter_status": adapter_dict,
            "active_owner": self.gateway.lease_manager.active_owner(),
            "lease_epoch": self.gateway.lease_manager.epoch,
            "dry_run": self.dry_run or self.gateway.dry_run,
        }
        return payload, False

    def _tool_computer_inspect(self, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        max_events = max(1, min(200, int(args.get("max_events", 20))))
        snap = self.gateway.world_state.snapshot()
        frame = self.adapter.grab_frame_som()
        frame_info: dict[str, Any] | None = None
        som_boxes: list[dict[str, Any]] = []
        if frame is not None:
            frame_info = {
                "timestamp_ms": frame.timestamp_ms,
                "source_label": frame.source_label,
                "width": frame.width,
                "height": frame.height,
            }
            som_boxes = [box.to_dict() for box in frame.som_boxes]

        payload = {
            "ok": True,
            "active_hwnd": snap.active_hwnd,
            "active_window_title": snap.active_window_title,
            "world_revision": snap.revision,
            "frame": frame_info,
            "som_boxes": som_boxes,
            "recent_events": [dict(ev) for ev in snap.recent_events[-max_events:]],
        }
        return payload, False

    def _tool_computer_execute(self, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        action = str(args.get("action", "")).strip()
        if action not in _ALLOWED_EXECUTE_ACTIONS:
            return {
                "ok": False,
                "executed": False,
                "error": f"UNSUPPORTED_ACTION:{action}",
                "allowed": sorted(_ALLOWED_EXECUTE_ACTIONS),
            }, True

        raw_params = args.get("params")
        action_params: dict[str, Any] = dict(raw_params) if isinstance(raw_params, dict) else {}
        action_id = str(args.get("action_id") or f"mcp_{uuid.uuid4().hex[:10]}")
        target = str(args.get("target", ""))

        lease_id_val = args.get("lease_id")
        lease_id = str(lease_id_val) if lease_id_val is not None else None
        lease_epoch_val = args.get("lease_epoch")
        lease_epoch = int(lease_epoch_val) if lease_epoch_val is not None else None
        expected_hwnd_val = args.get("expected_hwnd")
        expected_hwnd = int(expected_hwnd_val) if expected_hwnd_val is not None else None
        observed_rev_val = args.get("observed_revision")
        observed_rev = int(observed_rev_val) if observed_rev_val is not None else None
        max_skew_val = args.get("max_revision_skew")
        max_skew = int(max_skew_val) if max_skew_val is not None else None

        deadline_ns: int | None = None
        if args.get("deadline_ms") is not None:
            deadline_ns = time.monotonic_ns() + int(float(args["deadline_ms"]) * 1_000_000)

        arg_dry_run = bool(args.get("dry_run", False))
        effective_intent_dry_run: bool | None = True if (self.dry_run or arg_dry_run) else None

        raw_trust = args.get("trust_level")
        raw_se = args.get("side_effect")
        approval_token_val = args.get("approval_token")
        approval_token = str(approval_token_val) if approval_token_val is not None else None
        context_texts = _parse_context_texts(args.get("context_texts"))
        structured_box_norm = _parse_norm_box(args.get("structured_box_norm"), "structured_box_norm")
        visual_box_norm = _parse_norm_box(args.get("visual_box_norm"), "visual_box_norm")

        intent = build_authorized_intent(
            action_id=action_id,
            source="mcp",
            capability=f"computer.{action}",
            target=target,
            arguments=action_params,
            raw_trust_level=str(raw_trust) if raw_trust is not None else None,
            raw_side_effect=str(raw_se) if raw_se is not None else None,
            approval_token=approval_token,
            context_texts=context_texts,
            dry_run=effective_intent_dry_run,
            lease_id=lease_id,
            lease_epoch=lease_epoch,
            observed_revision=observed_rev,
            max_revision_skew=max_skew,
            deadline_ns=deadline_ns,
            expected_hwnd=expected_hwnd,
            structured_box_norm=structured_box_norm,
            visual_box_norm=visual_box_norm,
        )

        def _exec() -> dict[str, Any]:
            spec = ActionSpec(kind=cast(Any, action), params=action_params)
            res = self.adapter.send_input(spec)
            return {
                "ok": res.ok,
                "kind": res.kind,
                "detail": dict(res.detail),
                "dry_run": res.dry_run,
            }

        decision = self.gateway.dispatch(intent, _exec)
        payload = {
            "ok": decision.ok,
            "executed": decision.executed,
            "dry_run": decision.dry_run,
            "execution_mode": decision.execution_mode,
            "blocked_reason": decision.blocked_reason,
            "action_id": decision.action_id,
            "lease_epoch": decision.lease_epoch,
            "world_revision": decision.world_revision,
            "detail": dict(decision.detail),
        }
        return payload, not decision.ok

    def _tool_task_submit(self, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        goal = str(args.get("goal", "")).strip()
        if not goal:
            return {"ok": False, "error": "MISSING_GOAL"}, True

        task_id = str(args.get("task_id") or f"task_{uuid.uuid4().hex[:10]}")
        mission_id = str(args.get("mission_id") or "default")
        raw_meta = args.get("metadata")
        metadata: dict[str, Any] = dict(raw_meta) if isinstance(raw_meta, dict) else {}

        raw_steps = args.get("steps")
        steps: list[StepSpec] = []
        if isinstance(raw_steps, list):
            for idx, item in enumerate(raw_steps):
                if not isinstance(item, dict):
                    return {"ok": False, "error": f"INVALID_STEP_AT_INDEX_{idx}"}, True
                step_id = str(item.get("step_id") or f"step_{idx + 1}")
                action = str(item.get("action") or "").strip()
                if not action:
                    return {"ok": False, "error": f"MISSING_STEP_ACTION:{step_id}"}, True
                se_raw = str(item.get("side_effect", "read_only"))
                if se_raw not in _VALID_SIDE_EFFECTS:
                    return {"ok": False, "error": f"INVALID_SIDE_EFFECT:{se_raw}"}, True
                steps.append(
                    StepSpec(
                        step_id=step_id,
                        action=action,
                        params=dict(item["params"]) if isinstance(item.get("params"), dict) else {},
                        operation_id=str(item.get("operation_id", "")),
                        side_effect=cast(SideEffectKind, se_raw),
                        preconditions=[str(p) for p in (item.get("preconditions") or [])],
                        postconditions=[str(p) for p in (item.get("postconditions") or [])],
                        max_attempts=int(item.get("max_attempts", 2)),
                        reconcile_before_retry=bool(item.get("reconcile_before_retry", True)),
                    )
                )

        spec = TaskSpec(
            task_id=task_id,
            goal=goal,
            steps=steps,
            mission_id=mission_id,
            metadata=metadata,
        )
        snap = self.task_engine.submit(spec)
        if bool(args.get("run_now", False)):
            snap = self.task_engine.resume(task_id)
        return {"ok": True, "task": snap.to_dict()}, False

    def _tool_task_status(self, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        task_id_raw = args.get("task_id")
        if task_id_raw:
            task_id = str(task_id_raw)
            try:
                snap = self.task_engine.status(task_id)
            except KeyError:
                return {"ok": False, "error": f"TASK_NOT_FOUND:{task_id}"}, True
            return {"ok": True, "task": snap.to_dict()}, False

        status_filter: TaskStatus | None = None
        if args.get("status"):
            raw_st = str(args["status"]).upper()
            if raw_st not in _VALID_TASK_STATUSES:
                return {"ok": False, "error": f"INVALID_TASK_STATUS:{raw_st}"}, True
            status_filter = cast(TaskStatus, raw_st)

        mission_filter = str(args["mission_id"]) if args.get("mission_id") else None
        snaps = self.task_engine.list_tasks(status=status_filter, mission_id=mission_filter)
        return {
            "ok": True,
            "count": len(snaps),
            "tasks": [s.to_dict() for s in snaps],
        }, False

    def _tool_task_resume(self, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        task_id = str(args.get("task_id", "")).strip()
        if not task_id:
            return {"ok": False, "error": "MISSING_TASK_ID"}, True
        max_ticks = max(1, int(args.get("max_ticks", 100)))
        try:
            snap = self.task_engine.resume(task_id, max_ticks=max_ticks)
        except KeyError:
            return {"ok": False, "error": f"TASK_NOT_FOUND:{task_id}"}, True
        return {"ok": True, "task": snap.to_dict()}, False

    def _tool_task_cancel(self, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        task_id = str(args.get("task_id", "")).strip()
        if not task_id:
            return {"ok": False, "error": "MISSING_TASK_ID"}, True
        reason = str(args.get("reason") or "CANCELLED_VIA_MCP")
        try:
            snap = self.task_engine.cancel(task_id, reason=reason)
        except KeyError:
            return {"ok": False, "error": f"TASK_NOT_FOUND:{task_id}"}, True

        revoked_leases = self.gateway.lease_manager.revoke_owner(f"task:{task_id}")
        revoked_leases += self.gateway.lease_manager.revoke_owner(task_id)
        if isinstance(snap.metadata, dict):
            meta_lease_id = snap.metadata.get("lease_id")
            if isinstance(meta_lease_id, str) and meta_lease_id.strip():
                if self.gateway.lease_manager.revoke_lease(meta_lease_id.strip()):
                    revoked_leases += 1
        self.gateway.cancel_call(task_id)
        return {
            "ok": True,
            "task": snap.to_dict(),
            "revoked_leases": revoked_leases,
            "lease_epoch": self.gateway.lease_manager.epoch,
        }, False

    def _tool_skill_list(self, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        query = str(args.get("query", "")).strip()
        raw_items: list[Any]
        if self.skill_provider is not None:
            if query and hasattr(self.skill_provider, "search_skills"):
                raw_items = list(self.skill_provider.search_skills(query))
            else:
                raw_items = list(self.skill_provider.list_skills())
                if query:
                    needle = query.casefold()
                    raw_items = [
                        it
                        for it in raw_items
                        if needle in json.dumps(_normalize_skill_item(it), ensure_ascii=False).casefold()
                    ]
        else:
            names = list(self.adapter.list_skills())
            if query:
                needle = query.casefold()
                names = [n for n in names if needle in n.casefold()]
            raw_items = names

        skills = [_normalize_skill_item(item) for item in raw_items]
        return {
            "ok": True,
            "query": query,
            "count": len(skills),
            "skills": skills,
        }, False

    def _tool_skill_run(self, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        skill_id = str(args.get("skill_id") or args.get("skill_name") or "").strip()
        if not skill_id:
            return {"ok": False, "error": "MISSING_SKILL_ID"}, True

        raw_params = args.get("params")
        skill_params: dict[str, Any] = dict(raw_params) if isinstance(raw_params, dict) else {}
        action_id = str(args.get("action_id") or f"skill_{uuid.uuid4().hex[:10]}")

        lease_id_val = args.get("lease_id")
        lease_id = str(lease_id_val) if lease_id_val is not None else None
        lease_epoch_val = args.get("lease_epoch")
        lease_epoch = int(lease_epoch_val) if lease_epoch_val is not None else None
        expected_hwnd_val = args.get("expected_hwnd")
        expected_hwnd = int(expected_hwnd_val) if expected_hwnd_val is not None else None

        arg_dry_run = bool(args.get("dry_run", False))
        effective_intent_dry_run: bool | None = True if (self.dry_run or arg_dry_run) else None

        raw_trust = args.get("trust_level")
        raw_se = args.get("side_effect")
        approval_token_val = args.get("approval_token")
        approval_token = str(approval_token_val) if approval_token_val is not None else None
        context_texts = _parse_context_texts(args.get("context_texts"))

        intent = build_authorized_intent(
            action_id=action_id,
            source="mcp",
            capability="skill.run",
            target=skill_id,
            arguments=skill_params,
            raw_trust_level=str(raw_trust) if raw_trust is not None else None,
            raw_side_effect=str(raw_se) if raw_se is not None else None,
            approval_token=approval_token,
            context_texts=context_texts,
            dry_run=effective_intent_dry_run,
            lease_id=lease_id,
            lease_epoch=lease_epoch,
            expected_hwnd=expected_hwnd,
        )

        effective_dry_run = bool(self.dry_run or self.gateway.dry_run or arg_dry_run)

        def _exec() -> dict[str, Any]:
            if self.skill_provider is not None and hasattr(self.skill_provider, "run_skill"):
                res = invoke_skill_provider_compat(
                    self.skill_provider,
                    skill_id,
                    skill_params,
                    dry_run=effective_dry_run,
                    trust_level=cast(TrustLevel, intent.trust_level),
                    approval_token=approval_token,
                    context_texts=context_texts,
                    lease_id=lease_id,
                    lease_epoch=lease_epoch,
                )
            else:
                res = self.adapter.run_skill(skill_id, skill_params)
            return dict(res) if isinstance(res, dict) else {"ok": True, "result": res}

        decision = self.gateway.dispatch(intent, _exec)
        detail = dict(decision.detail)
        if (
            decision.ok
            and decision.dry_run
            and isinstance(self.skill_provider, _DefaultCatalogSkillProvider)
            and self.skill_provider.registry.get(skill_id) is not None
        ):
            sim = self.skill_provider.run_skill(skill_id, skill_params, dry_run=True)
            detail.update(sim)
        payload = {
            "ok": decision.ok,
            "executed": decision.executed,
            "dry_run": decision.dry_run,
            "execution_mode": decision.execution_mode,
            "blocked_reason": decision.blocked_reason,
            "skill_id": skill_id,
            "action_id": decision.action_id,
            "lease_epoch": decision.lease_epoch,
            "world_revision": decision.world_revision,
            "detail": detail,
        }
        return payload, not decision.ok

    def _find_incident_bundles(self) -> list[Path]:
        if not self.incident_root.exists():
            return []
        bundles = list(self.incident_root.rglob("incident_bundle.v2.json"))
        bundles.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return bundles

    def _tool_incident_inspect(self, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        incident_id = str(args.get("incident_id", "")).strip()
        limit = max(1, min(200, int(args.get("limit", 20))))

        if not incident_id:
            bundles = self._find_incident_bundles()
            items: list[dict[str, Any]] = []
            for bpath in bundles[:limit]:
                try:
                    data = json.loads(bpath.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(data, dict):
                    continue
                verdict = RepairBridge.read_verdict(bpath.parent)
                visual = data.get("visual_context")
                symptom = str(visual.get("gemini_symptom", "")) if isinstance(visual, dict) else ""
                items.append(
                    {
                        "incident_id": str(data.get("incident_id", bpath.parent.name)),
                        "session_id": str(data.get("session_id", "")),
                        "timestamp_utc_ms": int(data.get("timestamp_utc_ms", 0)),
                        "symptom": symptom,
                        "bundle_path": str(bpath.resolve()),
                        "has_verdict": verdict is not None,
                        "verdict": _serialize_verdict(verdict),
                    }
                )
            return {
                "ok": True,
                "incident_root": str(self.incident_root),
                "count": len(items),
                "incidents": items,
            }, False

        matched_path: Path | None = None
        matched_bundle: dict[str, Any] | None = None
        if "/" not in incident_id and "\\" not in incident_id and incident_id not in (".", ".."):
            direct_path = self.incident_root / incident_id / "incident_bundle.v2.json"
            if direct_path.is_file():
                try:
                    if direct_path.resolve().is_relative_to(self.incident_root.resolve()):
                        data = json.loads(direct_path.read_text(encoding="utf-8"))
                        if (
                            isinstance(data, dict)
                            and str(data.get("incident_id", direct_path.parent.name)) == incident_id
                        ):
                            matched_path = direct_path
                            matched_bundle = data
                except (OSError, json.JSONDecodeError):
                    pass

        if matched_path is None:
            for bpath in self._find_incident_bundles():
                try:
                    data = json.loads(bpath.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(data, dict):
                    continue
                if str(data.get("incident_id", bpath.parent.name)) == incident_id:
                    matched_path = bpath
                    matched_bundle = data
                    break

        if matched_path is None or matched_bundle is None:
            return {
                "ok": False,
                "incident_root": str(self.incident_root),
                "error": f"INCIDENT_NOT_FOUND:{incident_id}",
            }, True

        written_verdict_path = ""
        verdict_input = args.get("verdict")
        if verdict_input is not None:
            if not isinstance(verdict_input, dict):
                return {"ok": False, "error": "INVALID_VERDICT_OBJECT"}, True
            candidate = dict(verdict_input)
            candidate.setdefault("incident_id", incident_id)
            valid, parsed_verdict, err = CodingAgentDelegate.parse_verdict(
                candidate,
                expected_incident_id=incident_id,
            )
            if not valid or parsed_verdict is None:
                return {"ok": False, "incident_id": incident_id, "error": err}, True
            vpath = RepairBridge.write_verdict(matched_path.parent, parsed_verdict)
            written_verdict_path = str(vpath.resolve())

        current_verdict = RepairBridge.read_verdict(matched_path.parent)
        payload: dict[str, Any] = {
            "ok": True,
            "incident_id": incident_id,
            "bundle_path": str(matched_path.resolve()),
            "bundle": matched_bundle,
            "verdict": _serialize_verdict(current_verdict),
        }
        if written_verdict_path:
            payload["verdict_written_path"] = written_verdict_path
        return payload, False


__all__ = [
    "MCP_PROTOCOL_VERSION",
    "McpToolSpec",
    "PatchworkMcpServer",
    "SERVER_VERSION",
    "SUPPORTED_MCP_PROTOCOL_VERSIONS",
    "TOOL_NAME_ALIASES",
]
