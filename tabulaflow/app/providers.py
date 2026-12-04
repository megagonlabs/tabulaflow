"""Provider metadata shared by model discovery and configuration."""

from __future__ import annotations

from dataclasses import dataclass


KIMI_SUBSCRIPTION_MODELS = (
    "moonshotai:k3.1-pro",
    "moonshotai:k3.1-pro-highspeed",
    "moonshotai:k3",
    "moonshotai:k3-256k",
    "moonshotai:kimi-for-coding",
    "moonshotai:kimi-for-coding-highspeed",
)


@dataclass(frozen=True)
class ProviderEndpoint:
    """One user-selectable endpoint for an API-key provider."""

    label: str
    base_url: str
    models: tuple[str, ...] = ()
    uses_model_catalog: bool = True


@dataclass(frozen=True)
class ProviderSpec:
    """User-facing metadata for one Pydantic AI provider route."""

    id: str
    name: str
    catalog_ids: tuple[str, ...] = ()
    api_key_vars: tuple[str, ...] = ()
    base_url_var: str | None = None
    endpoints: tuple[ProviderEndpoint, ...] = ()
    default_endpoint: str | None = None


PROVIDER_SPECS: tuple[ProviderSpec, ...] = (
    ProviderSpec("openai", "OpenAI", ("openai",), ("OPENAI_API_KEY",)),
    ProviderSpec("anthropic", "Anthropic", ("anthropic",), ("ANTHROPIC_API_KEY",)),
    ProviderSpec("google", "Google Gemini", ("google",), ("GOOGLE_API_KEY", "GEMINI_API_KEY")),
    ProviderSpec("deepseek", "DeepSeek", ("deepseek",), ("DEEPSEEK_API_KEY",)),
    ProviderSpec("openrouter", "OpenRouter", ("openrouter",), ("OPENROUTER_API_KEY",)),
    ProviderSpec("vercel", "Vercel AI Gateway", ("vercel",)),
    ProviderSpec("azure", "Azure OpenAI", ("azure",)),
    ProviderSpec("google-cloud", "Google Cloud", ("google-vertex", "google-vertex-anthropic")),
    ProviderSpec("bedrock", "Amazon Bedrock", ("amazon-bedrock",)),
    ProviderSpec("groq", "Groq", ("groq",), ("GROQ_API_KEY",)),
    ProviderSpec("mistral", "Mistral", ("mistral",), ("MISTRAL_API_KEY",)),
    ProviderSpec("cerebras", "Cerebras", ("cerebras",), ("CEREBRAS_API_KEY",)),
    ProviderSpec("cohere", "Cohere", ("cohere",), ("CO_API_KEY",)),
    ProviderSpec("crusoe", "Crusoe", ("crusoe",), ("CRUSOE_API_KEY",)),
    ProviderSpec("xai", "xAI", ("xai",), ("XAI_API_KEY",)),
    ProviderSpec(
        "moonshotai",
        "Kimi (Moonshot AI)",
        ("moonshotai",),
        ("MOONSHOTAI_API_KEY",),
        base_url_var="MOONSHOTAI_BASE_URL",
        endpoints=(
            ProviderEndpoint(
                "Kimi subscription · Global",
                "https://api.kimi.ai/coding/v1",
                KIMI_SUBSCRIPTION_MODELS,
                False,
            ),
            ProviderEndpoint(
                "Kimi subscription · Mainland China",
                "https://api.kimi.com/coding/v1",
                KIMI_SUBSCRIPTION_MODELS,
                False,
            ),
            ProviderEndpoint("Moonshot API · Global", "https://api.moonshot.ai/v1"),
            ProviderEndpoint("Moonshot API · Mainland China", "https://api.moonshot.cn/v1"),
        ),
        default_endpoint="https://api.kimi.com/coding/v1",
    ),
    ProviderSpec("fireworks", "Fireworks AI", ("fireworks-ai",), ("FIREWORKS_API_KEY",)),
    ProviderSpec("together", "Together AI", ("togetherai",), ("TOGETHER_API_KEY",)),
    ProviderSpec("huggingface", "Hugging Face", ("huggingface",), ("HF_TOKEN",)),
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


def provider_endpoint(provider_id: str, base_url: str) -> ProviderEndpoint | None:
    """Return the endpoint matching a provider base URL."""
    normalized = base_url.rstrip("/")
    return next(
        (
            endpoint
            for endpoint in provider_spec(provider_id).endpoints
            if endpoint.base_url.rstrip("/") == normalized
        ),
        None,
    )
