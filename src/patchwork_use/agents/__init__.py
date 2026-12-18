"""MCP server (v1 & v2) and coding-agent delegation interfaces for ``patchwork-use``."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .._lazy import attach_lazy

if TYPE_CHECKING:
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
    from .mcp_v2 import (
        MCP_V2_TOOL_NAMES,
        PatchworkMcpV2Server,
    )

_EXPORTS: dict[str, tuple[str, str]] = {
    "VALID_VERDICT_DECISIONS": (".delegation", "VALID_VERDICT_DECISIONS"),
    "CodingAgentDelegate": (".delegation", "CodingAgentDelegate"),
    "DelegationPacket": (".delegation", "DelegationPacket"),
    "VerdictDecision": (".delegation", "VerdictDecision"),
    "MCP_PROTOCOL_VERSION": (".mcp_server", "MCP_PROTOCOL_VERSION"),
    "SERVER_VERSION": (".mcp_server", "SERVER_VERSION"),
    "McpToolSpec": (".mcp_server", "McpToolSpec"),
    "PatchworkMcpServer": (".mcp_server", "PatchworkMcpServer"),
    "MCP_V2_TOOL_NAMES": (".mcp_v2", "MCP_V2_TOOL_NAMES"),
    "PatchworkMcpV2Server": (".mcp_v2", "PatchworkMcpV2Server"),
}

__getattr__, __dir__ = attach_lazy(__name__, globals(), _EXPORTS)

__all__ = [
    "CodingAgentDelegate",
    "DelegationPacket",
    "MCP_PROTOCOL_VERSION",
    "MCP_V2_TOOL_NAMES",
    "McpToolSpec",
    "PatchworkMcpServer",
    "PatchworkMcpV2Server",
    "SERVER_VERSION",
    "VALID_VERDICT_DECISIONS",
    "VerdictDecision",
]
