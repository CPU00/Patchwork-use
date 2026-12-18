"""Multi-provider abstractions and capability-based routing for Patchwork-Use."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .._lazy import attach_lazy

if TYPE_CHECKING:
    from .anthropic_provider import (
        ANTHROPIC_CAPABILITIES,
        AnthropicConfig,
        AnthropicProvider,
        AnthropicTransport,
    )
    from .base import (
        ModelCapability,
        ModelProvider,
        PrivacyMode,
        ProviderMetrics,
        ProviderRequest,
        ProviderResponse,
        ProviderTier,
        is_rate_limit_error,
    )
    from .cli_agent_provider import (
        DEFAULT_CLI_AGENT_CAPABILITIES,
        DEFAULT_CLI_AGENT_PURPOSES,
        CliAgentConfig,
        CliAgentProvider,
        CliKind,
        CliRunnerFn,
    )
    from .gemini_provider import GEMINI_CAPABILITIES, GeminiProvider
    from .openai_compat_provider import (
        DEFAULT_OPENAI_COMPAT_CAPABILITIES,
        HttpJsonTransport,
        OpenAICompatConfig,
        OpenAICompatProvider,
    )
    from .router import CapabilityRouter

_EXPORTS: dict[str, tuple[str, str]] = {
    "ANTHROPIC_CAPABILITIES": (".anthropic_provider", "ANTHROPIC_CAPABILITIES"),
    "AnthropicConfig": (".anthropic_provider", "AnthropicConfig"),
    "AnthropicProvider": (".anthropic_provider", "AnthropicProvider"),
    "AnthropicTransport": (".anthropic_provider", "AnthropicTransport"),
    "ModelCapability": (".base", "ModelCapability"),
    "ModelProvider": (".base", "ModelProvider"),
    "PrivacyMode": (".base", "PrivacyMode"),
    "ProviderMetrics": (".base", "ProviderMetrics"),
    "ProviderRequest": (".base", "ProviderRequest"),
    "ProviderResponse": (".base", "ProviderResponse"),
    "ProviderTier": (".base", "ProviderTier"),
    "is_rate_limit_error": (".base", "is_rate_limit_error"),
    "DEFAULT_CLI_AGENT_CAPABILITIES": (".cli_agent_provider", "DEFAULT_CLI_AGENT_CAPABILITIES"),
    "DEFAULT_CLI_AGENT_PURPOSES": (".cli_agent_provider", "DEFAULT_CLI_AGENT_PURPOSES"),
    "CliAgentConfig": (".cli_agent_provider", "CliAgentConfig"),
    "CliAgentProvider": (".cli_agent_provider", "CliAgentProvider"),
    "CliKind": (".cli_agent_provider", "CliKind"),
    "CliRunnerFn": (".cli_agent_provider", "CliRunnerFn"),
    "GEMINI_CAPABILITIES": (".gemini_provider", "GEMINI_CAPABILITIES"),
    "GeminiProvider": (".gemini_provider", "GeminiProvider"),
    "DEFAULT_OPENAI_COMPAT_CAPABILITIES": (".openai_compat_provider", "DEFAULT_OPENAI_COMPAT_CAPABILITIES"),
    "HttpJsonTransport": (".openai_compat_provider", "HttpJsonTransport"),
    "OpenAICompatConfig": (".openai_compat_provider", "OpenAICompatConfig"),
    "OpenAICompatProvider": (".openai_compat_provider", "OpenAICompatProvider"),
    "CapabilityRouter": (".router", "CapabilityRouter"),
}

__getattr__, __dir__ = attach_lazy(__name__, globals(), _EXPORTS)

__all__ = [
    "ANTHROPIC_CAPABILITIES",
    "AnthropicConfig",
    "AnthropicProvider",
    "AnthropicTransport",
    "CapabilityRouter",
    "CliAgentConfig",
    "CliAgentProvider",
    "CliKind",
    "CliRunnerFn",
    "DEFAULT_CLI_AGENT_CAPABILITIES",
    "DEFAULT_CLI_AGENT_PURPOSES",
    "DEFAULT_OPENAI_COMPAT_CAPABILITIES",
    "GEMINI_CAPABILITIES",
    "GeminiProvider",
    "HttpJsonTransport",
    "ModelCapability",
    "ModelProvider",
    "OpenAICompatConfig",
    "OpenAICompatProvider",
    "PrivacyMode",
    "ProviderMetrics",
    "ProviderRequest",
    "ProviderResponse",
    "ProviderTier",
    "is_rate_limit_error",
]
