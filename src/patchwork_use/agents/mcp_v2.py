"""MCP v2 JSON-RPC 2.0 stdio server exposing the 8 canonical meta-tools + Code Mode."""

from __future__ import annotations

from collections.abc import Sequence
import json
from pathlib import Path
import sys
from typing import Any, TextIO

from ..kernel.types import ExecutionProfile
from ..runtime.session import PatchworkHost, Session
from ..spi.pack import DomainPack
from .mcp_server import (
    MCP_PROTOCOL_VERSION,
    SERVER_VERSION,
    SUPPORTED_MCP_PROTOCOL_VERSIONS,
    McpToolSpec,
    _jsonrpc_error,
    _jsonrpc_result,
)

MCP_V2_TOOL_NAMES: tuple[str, ...] = (
    "session_open",
    "capability_search",
    "observe",
    "act",
    "run",
    "recipe",
    "verify",
    "artifact_get",
)


class PatchworkMcpV2Server:
    """Zero-external-dependency MCP v2 server exposing 8 coarse-grained meta-tools."""

    def __init__(
        self,
        *,
        packs: Sequence[DomainPack | Path | str] = (),
        profile: ExecutionProfile = "fast",
        dry_run: bool = False,
        host: PatchworkHost | None = None,
    ) -> None:
        self.host: PatchworkHost = (
            host
            if host is not None
            else PatchworkHost(packs=packs, default_profile=profile, default_dry_run=dry_run)
        )
        self.profile: ExecutionProfile = profile
        self.dry_run: bool = bool(dry_run)
        self._default_session: Session | None = None
        self._tools: list[McpToolSpec] = self._build_tool_specs()

    def __enter__(self) -> PatchworkMcpV2Server:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        self.host.close_all()
        self._default_session = None

    def _build_tool_specs(self) -> list[McpToolSpec]:
        return [
            McpToolSpec(
                name="session_open",
                description="Open a Patchwork-Use domain session and return a concise capability summary.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "domain": {"type": "string", "default": "default"},
                        "profile": {"type": "string", "enum": ["fast", "default", "strict"]},
                        "dry_run": {"type": "boolean"},
                    },
                },
                annotations={"readOnlyHint": False, "idempotentHint": False},
            ),
            McpToolSpec(
                name="capability_search",
                description="Progressively discover capabilities matching a query.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string"},
                        "query": {"type": "string", "default": ""},
                        "limit": {"type": "integer", "default": 20},
                    },
                },
                annotations={"readOnlyHint": True, "idempotentHint": True},
            ),
            McpToolSpec(
                name="observe",
                description="Observe typed WorldModel state (full snapshot or incremental delta via since).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string"},
                        "scope": {"type": "string"},
                        "detail": {
                            "type": "string",
                            "enum": ["semantic", "ui", "visual"],
                            "default": "semantic",
                        },
                        "since": {"type": "integer"},
                    },
                },
                annotations={"readOnlyHint": True, "idempotentHint": True},
            ),
            McpToolSpec(
                name="act",
                description="Execute a single routed capability with optional local expectation assertions.",
                input_schema={
                    "type": "object",
                    "required": ["capability"],
                    "properties": {
                        "session_id": {"type": "string"},
                        "capability": {"type": "string"},
                        "args": {"type": "object"},
                        "expect": {"type": ["object", "array"]},
                        "confirm_commit": {"type": "boolean", "default": False},
                        "min_confidence": {"type": "number", "default": 0.7},
                        "latency_budget_ms": {"type": "number"},
                    },
                },
                annotations={"readOnlyHint": False, "idempotentHint": False},
            ),
            McpToolSpec(
                name="run",
                description=(
                    "Code Mode: execute a restricted Python program locally against the pw API in 1 turn."
                ),
                input_schema={
                    "type": "object",
                    "required": ["program"],
                    "properties": {
                        "session_id": {"type": "string"},
                        "program": {"type": "string"},
                        "inputs": {"type": "object"},
                        "budget": {"type": "object"},
                    },
                },
                annotations={"readOnlyHint": False, "idempotentHint": False},
            ),
            McpToolSpec(
                name="recipe",
                description=(
                    "Run a parameterized domain recipe or list available recipes (when name is omitted)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string"},
                        "name": {"type": "string"},
                        "params": {"type": "object"},
                    },
                },
                annotations={"readOnlyHint": False, "idempotentHint": False},
            ),
            McpToolSpec(
                name="verify",
                description=(
                    "Independently evaluate expectations, file assertions, and registered domain verifiers."
                ),
                input_schema={
                    "type": "object",
                    "required": ["assertions"],
                    "properties": {
                        "session_id": {"type": "string"},
                        "assertions": {"type": ["object", "array"]},
                    },
                },
                annotations={"readOnlyHint": True, "idempotentHint": True},
            ),
            McpToolSpec(
                name="artifact_get",
                description=(
                    "Retrieve an artifact handle on demand in metadata, text, json, or base64 format."
                ),
                input_schema={
                    "type": "object",
                    "required": ["handle"],
                    "properties": {
                        "session_id": {"type": "string"},
                        "handle": {"type": "string"},
                        "format": {"type": "string", "default": "auto"},
                        "max_bytes": {"type": "integer"},
                        "region": {"type": "object"},
                    },
                },
                annotations={"readOnlyHint": True, "idempotentHint": True},
            ),
        ]

    def _resolve_session(self, session_id: str | None) -> Session:
        if session_id:
            sess = self.host.get_session(session_id)
            if sess is not None:
                return sess
        if self._default_session is None:
            self._default_session = self.host.open_session(
                domain="default",
                profile=self.profile,
                dry_run=self.dry_run,
            )
        return self._default_session

    def _call_tool(self, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        sid = str(args.get("session_id") or "").strip() or None

        if name == "session_open":
            domain = str(args.get("domain") or "default").strip()
            prof = args.get("profile")
            dry = args.get("dry_run")
            sess = self.host.open_session(
                domain=domain,
                profile=prof if prof in ("fast", "default", "strict") else None,
                dry_run=bool(dry) if dry is not None else None,
            )
            self._default_session = sess
            env = sess.session_info()
            return env.to_dict(), not env.ok

        sess = self._resolve_session(sid)

        if name == "capability_search":
            env = sess.capability_search(
                query=str(args.get("query") or ""),
                limit=int(args.get("limit") or 20),
            )
            return env.to_dict(), not env.ok

        if name == "observe":
            since_raw = args.get("since")
            since_int = int(since_raw) if since_raw is not None else None
            env = sess.observe(
                scope=str(args["scope"]) if args.get("scope") else None,
                detail=str(args.get("detail") or "semantic"),
                since=since_int,
            )
            return env.to_dict(), not env.ok

        if name == "act":
            cap = str(args.get("capability") or "").strip()
            if not cap:
                return {"ok": False, "status": "failed", "summary": "MISSING_CAPABILITY"}, True
            env = sess.act(
                cap,
                dict(args.get("args") or {}),
                expect=args.get("expect"),
                confirm_commit=bool(args.get("confirm_commit", False)),
                min_confidence=float(args.get("min_confidence", 0.7)),
                latency_budget_ms=(
                    float(args["latency_budget_ms"]) if args.get("latency_budget_ms") is not None else None
                ),
            )
            return env.to_dict(), not env.ok

        if name == "run":
            program = str(args.get("program") or "")
            env = sess.run(
                program,
                inputs=dict(args.get("inputs") or {}),
                budget=dict(args.get("budget") or {}),
            )
            return env.to_dict(), not env.ok

        if name == "recipe":
            rec_name = str(args.get("name") or "").strip()
            if not rec_name:
                items = sess.list_recipes()
                return {
                    "ok": True,
                    "status": "ok",
                    "summary": f"{len(items)} recipes available",
                    "state_delta": {},
                    "evidence": [],
                    "artifacts": [],
                    "cost": {},
                    "data": {"recipes": items},
                }, False
            env = sess.recipe(rec_name, dict(args.get("params") or {}))
            return env.to_dict(), not env.ok

        if name == "verify":
            assertions = args.get("assertions")
            if assertions is None:
                return {"ok": False, "status": "failed", "summary": "MISSING_ASSERTIONS"}, True
            env = sess.verify(assertions)
            return env.to_dict(), not env.ok

        if name == "artifact_get":
            handle = str(args.get("handle") or "").strip()
            if not handle:
                return {"ok": False, "status": "failed", "summary": "MISSING_HANDLE"}, True
            env = sess.artifact_get(
                handle,
                format=str(args.get("format") or "auto"),
                max_bytes=int(args["max_bytes"]) if args.get("max_bytes") is not None else None,
                region=dict(args["region"]) if isinstance(args.get("region"), dict) else None,
            )
            return env.to_dict(), not env.ok

        return {"ok": False, "status": "failed", "summary": f"UNKNOWN_TOOL:{name}"}, True

    def handle_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(message, dict):
            return _jsonrpc_error(None, -32600, "Invalid Request")

        req_id = message.get("id")
        method = str(message.get("method") or "")
        raw_params = message.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}

        if method == "notifications/initialized":
            return None

        if method == "initialize":
            client_ver = str(params.get("protocolVersion") or "")
            negotiated = client_ver if client_ver in SUPPORTED_MCP_PROTOCOL_VERSIONS else MCP_PROTOCOL_VERSION
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": "patchwork-use-v2",
                        "version": SERVER_VERSION,
                    },
                },
            )

        if method == "ping":
            return _jsonrpc_result(req_id, {})

        if method == "tools/list":
            return _jsonrpc_result(
                req_id,
                {"tools": [spec.to_mcp_dict() for spec in self._tools]},
            )

        if method == "tools/call":
            tool_name = str(params.get("name") or "").strip()
            tool_args = params.get("arguments")
            if not isinstance(tool_args, dict):
                tool_args = {}
            if tool_name not in MCP_V2_TOOL_NAMES:
                return _jsonrpc_error(req_id, -32602, f"Unknown tool: {tool_name}")
            payload, is_err = self._call_tool(tool_name, tool_args)
            return _jsonrpc_result(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                payload, ensure_ascii=False, separators=(",", ":"), default=str
                            ),
                        }
                    ],
                    "structuredContent": payload,
                    "isError": bool(is_err),
                },
            )

        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    def serve_stdio(
        self,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
    ) -> None:
        in_stream = stdin if stdin is not None else sys.stdin
        out_stream = stdout if stdout is not None else sys.stdout
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                resp = _jsonrpc_error(None, -32700, "Parse error")
            else:
                resp = self.handle_message(msg)
            if resp is not None:
                out_stream.write(
                    json.dumps(resp, ensure_ascii=False, separators=(",", ":"), default=str) + "\n"
                )
                out_stream.flush()


__all__ = [
    "MCP_V2_TOOL_NAMES",
    "PatchworkMcpV2Server",
]
