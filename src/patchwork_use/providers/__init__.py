"""Multi-provider abstractions and capability-based routing for Patchwork-Use."""

from __future__ import annotations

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
