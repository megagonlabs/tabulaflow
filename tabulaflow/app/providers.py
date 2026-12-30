"""Provider metadata shared by model discovery and configuration."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TypeAlias

from tabulaflow.agents.kimi import KIMI_CODE_CHINA_BASE_URL, KIMI_CODE_GLOBAL_BASE_URL, MOONSHOTAI_DEFAULT_BASE_URL
from tabulaflow.app.config import (
    ChatGPTPreference,
    ClaudeCodePreference,
    ConnectionPreference,
    EndpointConnection,
)

CHATGPT_ACCOUNT_LABEL = "ChatGPT account"

CLAUDE_SUBSCRIPTION_MODELS = ("anthropic:claude-opus-5-5", "anthropic:claude-sonnet-5-5", "anthropic:claude-fable-5-2")

KIMI_SUBSCRIPTION_MODELS = (
    "moonshotai:k3.1-pro",
    "moonshotai:k3.1-pro-highspeed",
    "moonshotai:k3",
    "moonshotai:k3-256k",
    "moonshotai:kimi-for-coding",
    "moonshotai:kimi-for-coding-highspeed",
)


@dataclass(frozen=True)
class ProviderConnectionSpec:
    """One user-selectable connection for an API-key provider."""

    label: str
    base_url: str
    models: tuple[str, ...] = ()
    uses_model_catalog: bool = True
    recommended_main_models: tuple[str, ...] = ()
    incompatible_model_prefixes: tuple[str, ...] = ()
    credential_help: str = ""


@dataclass(frozen=True)
class ProviderSpec:
    """User-facing metadata for one Pydantic AI provider route."""

    id: str
    name: str
    catalog_ids: tuple[str, ...] = ()
    api_key_vars: tuple[str, ...] = ()
    recommended_main_models: tuple[str, ...] = ()
    """Recommended main models, most preferred first; the first a connection offers is recommended."""
    base_url_var: str | None = None
    connections: tuple[ProviderConnectionSpec, ...] = ()
    default_connection: str | None = None
    default_base_url: str = ""
    credential_help: str = ""
    connect_hint: str = ""
    """Ways to connect beyond an API key, shown in the provider picker."""

    @property
    def featured(self) -> bool:
        """Whether TabulaFlow recommends a model from this provider."""
        return bool(self.recommended_main_models or any(c.recommended_main_models for c in self.connections))


PROVIDER_SPECS: tuple[ProviderSpec, ...] = (
    ProviderSpec(
        "openai",
        "OpenAI",
        ("openai",),
        ("OPENAI_API_KEY",),
        recommended_main_models=("openai:gpt-6.2-sol", "openai:gpt-6-luna"),
        credential_help="Create an API key at https://platform.openai.com/api-keys and paste it below.",
        connect_hint="ChatGPT sign-in or API key",
    ),
    ProviderSpec(
        "anthropic",
        "Anthropic",
        ("anthropic",),
        ("ANTHROPIC_API_KEY",),
        connect_hint="Claude subscription or API key",
        recommended_main_models=("anthropic:claude-opus-5-5",),
    ),
    ProviderSpec(
        "moonshotai",
        "Kimi (Moonshot AI)",
        ("moonshotai",),
        ("MOONSHOTAI_API_KEY",),
        base_url_var="MOONSHOTAI_BASE_URL",
        connections=(
            ProviderConnectionSpec(
                "Kimi subscription (Global)",
                KIMI_CODE_GLOBAL_BASE_URL,
                models=KIMI_SUBSCRIPTION_MODELS,
                uses_model_catalog=False,
                recommended_main_models=("moonshotai:k3.1-pro",),
                incompatible_model_prefixes=("kimi-k",),
                credential_help="Use a Kimi Code membership key from https://www.kimi.ai/code/console",
            ),
            ProviderConnectionSpec(
                "Kimi subscription (Mainland China)",
                KIMI_CODE_CHINA_BASE_URL,
                models=KIMI_SUBSCRIPTION_MODELS,
                uses_model_catalog=False,
                recommended_main_models=("moonshotai:k3.1-pro",),
                incompatible_model_prefixes=("kimi-k",),
                credential_help="Use a Kimi Code membership key from https://www.kimi.com/code/console",
            ),
            ProviderConnectionSpec(
                "Moonshot API (Global)",
                MOONSHOTAI_DEFAULT_BASE_URL,
                recommended_main_models=("moonshotai:kimi-k3.1-pro",),
                incompatible_model_prefixes=("k3", "kimi-for-coding"),
                credential_help="Use a Moonshot API key from https://platform.kimi.ai/console/api-keys",
            ),
            ProviderConnectionSpec(
                "Moonshot API (Mainland China)",
                "https://api.moonshot.cn/v1",
                recommended_main_models=("moonshotai:kimi-k3.1-pro",),
                incompatible_model_prefixes=("k3", "kimi-for-coding"),
                credential_help="Use a Moonshot API key from https://platform.kimi.com/console/api-keys",
            ),
        ),
        default_connection=KIMI_CODE_CHINA_BASE_URL,
        default_base_url=MOONSHOTAI_DEFAULT_BASE_URL,
        connect_hint="subscription or API key",
    ),
    ProviderSpec(
        "deepseek",
        "DeepSeek",
        ("deepseek",),
        ("DEEPSEEK_API_KEY",),
        recommended_main_models=("deepseek:deepseek-v4-pro",),
    ),
    ProviderSpec(
        "google",
        "Google Gemini",
        ("google",),
        ("GOOGLE_API_KEY", "GEMINI_API_KEY"),
        recommended_main_models=("google:gemini-4-neon",),
    ),
    ProviderSpec(
        "openrouter",
        "OpenRouter",
        ("openrouter",),
        ("OPENROUTER_API_KEY",),
        recommended_main_models=("openrouter:openai/gpt-6.2-sol",),
    ),
    ProviderSpec("vercel", "Vercel AI Gateway", ("vercel",)),
    ProviderSpec("azure", "Azure OpenAI", ("azure",)),
    ProviderSpec("google-cloud", "Google Cloud", ("google-vertex", "google-vertex-anthropic")),
    ProviderSpec("bedrock", "Amazon Bedrock", ("amazon-bedrock",)),
    ProviderSpec("groq", "Groq", ("groq",), ("GROQ_API_KEY",)),
    ProviderSpec("mistral", "Mistral", ("mistral",), ("MISTRAL_API_KEY",)),
    ProviderSpec("cerebras", "Cerebras", ("cerebras",), ("CEREBRAS_API_KEY",)),
    ProviderSpec("crusoe", "Crusoe", ("crusoe",), ("CRUSOE_API_KEY",)),
    ProviderSpec("xai", "xAI", ("xai",), ("XAI_API_KEY",)),
    ProviderSpec("fireworks", "Fireworks AI", ("fireworks-ai",), ("FIREWORKS_API_KEY",)),
    ProviderSpec("together", "Together AI", ("togetherai",), ("TOGETHER_API_KEY",)),
    ProviderSpec("github-copilot", "GitHub Copilot", ("github-copilot",)),
    ProviderSpec("nebius", "Nebius AI Studio", ("nebius",), ("NEBIUS_API_KEY",)),
    ProviderSpec("ovhcloud", "OVHcloud AI Endpoints", ("ovhcloud",), ("OVHCLOUD_API_KEY",)),
    ProviderSpec("alibaba", "Alibaba Cloud Model Studio", ("alibaba",), ("ALIBABA_API_KEY", "DASHSCOPE_API_KEY")),
    ProviderSpec("snowflake", "Snowflake Cortex", ("snowflake-cortex",)),
    ProviderSpec("zai", "Z.AI", ("zai",), ("ZAI_API_KEY",)),
    ProviderSpec("ollama", "Ollama", ("ollama-cloud",)),
    ProviderSpec("vllm", "vLLM"),
)

_PROVIDER_BY_ID = {provider.id: provider for provider in PROVIDER_SPECS}


def provider_spec(provider_id: str) -> ProviderSpec:
    """Return metadata for a provider prefix."""
    return _PROVIDER_BY_ID.get(provider_id, ProviderSpec(provider_id, provider_id))


def api_key_detected(provider: ProviderSpec) -> bool:
    """Whether the environment sets one of the provider's API keys."""
    return any(os.getenv(variable, "").strip() for variable in provider.api_key_vars)


def resolve_provider_connection(
    provider: ProviderSpec,
    endpoint_connections: Mapping[str, EndpointConnection],
    *,
    use_default: bool = True,
) -> ProviderConnectionSpec | None:
    """Resolve the saved or environment connection, optionally using the runtime default."""
    saved = endpoint_connections.get(provider.id)
    base_url = saved.base_url if saved is not None and saved.source == "saved" else ""
    if not base_url and (variable := provider.base_url_var) is not None:
        base_url = os.getenv(variable, "")
    base_url = base_url.strip().rstrip("/")
    if use_default and not base_url:
        base_url = provider.default_base_url
    return next((connection for connection in provider.connections if connection.base_url == base_url), None)


def model_matches_connection(model: str, connection: ProviderConnectionSpec | None) -> bool:
    """Whether an app model selection belongs to a provider connection."""
    if connection is None:
        return True
    _, _, model_name = model.partition(":")
    return not model_name.startswith(connection.incompatible_model_prefixes)


def provider_recommendations(provider: ProviderSpec, connection: ProviderConnectionSpec | None) -> tuple[str, ...]:
    """Return the recommended main models for a provider connection, most preferred first."""
    return (connection.recommended_main_models if connection else ()) or provider.recommended_main_models


def connection_lists_models(provider_id: str, preferences: Mapping[str, ConnectionPreference]) -> bool:
    """Whether the connection's own model list decides which models are offered, as for vLLM and ChatGPT."""
    return provider_id == "vllm" or isinstance(preferences.get(provider_id), ChatGPTPreference)


ConnectionRoute: TypeAlias = tuple[str, ProviderConnectionSpec | None, ChatGPTPreference | ClaudeCodePreference | None]


def connection_route(
    provider_id: str,
    preferences: Mapping[str, ConnectionPreference],
    endpoints: Mapping[str, EndpointConnection],
) -> ConnectionRoute:
    """Identify what serves a provider's models: the provider, its endpoint connection, and any subscription."""
    preference = preferences.get(provider_id)
    subscription = preference if isinstance(preference, (ChatGPTPreference, ClaudeCodePreference)) else None
    return provider_id, resolve_provider_connection(provider_spec(provider_id), endpoints), subscription


def connection_label(
    provider: ProviderSpec,
    connection: ProviderConnectionSpec | None,
    preference: ConnectionPreference | None,
) -> str:
    """Name the route serving a provider's models, such as its subscription or region."""
    if isinstance(preference, ChatGPTPreference):
        return CHATGPT_ACCOUNT_LABEL
    if isinstance(preference, ClaudeCodePreference):
        return "Claude subscription"
    return connection.label if connection is not None else provider.name
