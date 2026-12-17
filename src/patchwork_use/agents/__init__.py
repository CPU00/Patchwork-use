"""MCP server and coding-agent delegation interfaces for ``patchwork-use``."""

from __future__ import annotations

from .delegation import (
    VALID_VERDICT_DECISIONS,
    CodingAgentDelegate,
    DelegationPacket,
    VerdictDecision,
)
from .mcp_server import (
    MCP_PROTOCOL_VERSION,
    SERVER_VERSION,
    McpToolSpec,
    PatchworkMcpServer,
)

__all__ = [
    "CodingAgentDelegate",
    "DelegationPacket",
    "MCP_PROTOCOL_VERSION",
    "McpToolSpec",
    "PatchworkMcpServer",
    "SERVER_VERSION",
    "VALID_VERDICT_DECISIONS",
    "VerdictDecision",
]
