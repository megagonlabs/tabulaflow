"""Kimi Code support for Moonshot AI models."""

from __future__ import annotations

import os

from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.profiles import ModelProfile, merge_profile
from pydantic_ai.profiles.openai import OpenAIModelProfile, OpenAIReasoningEffort
from pydantic_ai.providers.moonshotai import MoonshotAIProvider

from tabulaflow.agents.runtime import provider_credentials

KIMI_CODE_GLOBAL_BASE_URL = "https://api.kimi.ai/coding/v1"
KIMI_CODE_CHINA_BASE_URL = "https://api.kimi.com/coding/v1"
MOONSHOTAI_DEFAULT_BASE_URL = "https://api.moonshot.ai/v1"


def moonshotai_base_url(base_url: str | None = None) -> str:
    """Resolve the configured Moonshot AI endpoint."""
    credentials = provider_credentials().get("moonshotai")
    configured = (
        base_url
        or (credentials.base_url if credentials is not None else None)
        or os.getenv("MOONSHOTAI_BASE_URL")
        or MOONSHOTAI_DEFAULT_BASE_URL
    )
    return configured.strip().rstrip("/")


def is_kimi_code_endpoint(base_url: str | None = None) -> bool:
    """Whether the configured endpoint uses the Kimi Code Responses API."""
    return moonshotai_base_url(base_url) in {KIMI_CODE_GLOBAL_BASE_URL, KIMI_CODE_CHINA_BASE_URL}


def kimi_code_model_profile(model_name: str) -> ModelProfile:
    """Return the Kimi Code Responses profile for a subscription model."""
    base = MoonshotAIProvider.model_profile(model_name)
    normalized = model_name.lower()
    efforts: frozenset[OpenAIReasoningEffort]
    if normalized.startswith("k3.1-pro"):
        efforts = frozenset({"low", "high", "max"})
        always_enabled = True
    elif normalized.startswith(("k3", "kimi-for-coding")):
        efforts = (
            frozenset({"none"})
            if normalized == "kimi-for-coding-highspeed"
            else frozenset({"none", "low", "high", "max"})
        )
        always_enabled = False
    else:
        return base or ModelProfile()
    return merge_profile(
        base,
        OpenAIModelProfile(
            supports_thinking=True,
            thinking_always_enabled=always_enabled,
            openai_reasoning_efforts=efforts,
            openai_responses_supports_max_reasoning_effort=True,
        ),
    )


class _KimiCodeProvider(MoonshotAIProvider):
    """Pydantic AI provider for Kimi Code membership endpoints."""

    @staticmethod
    def model_profile(model_name: str) -> ModelProfile | None:
        return kimi_code_model_profile(model_name)


def build_kimi_code_model(
    model_name: str,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
) -> OpenAIResponsesModel:
    """Build a Pydantic AI Responses model backed by a Kimi subscription."""
    credentials = provider_credentials().get("moonshotai")
    api_key = api_key or (credentials.api_key if credentials is not None else None)
    resolved_base_url = moonshotai_base_url(base_url)
    provider = (
        _KimiCodeProvider(base_url=resolved_base_url)
        if api_key is None
        else _KimiCodeProvider(api_key=api_key, base_url=resolved_base_url)
    )
    return OpenAIResponsesModel(model_name, provider=provider)
