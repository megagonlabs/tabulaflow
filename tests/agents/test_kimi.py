from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from pydantic_ai import UserError
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
from pydantic_ai.profiles.openai import OpenAIModelProfile
from typing_extensions import cast

from tabulaflow.agents.kimi import (
    KIMI_CODE_CHINA_BASE_URL,
    KIMI_CODE_GLOBAL_BASE_URL,
    MOONSHOTAI_DEFAULT_BASE_URL,
    build_kimi_code_model,
    is_kimi_code_endpoint,
    kimi_code_model_profile,
    moonshotai_base_url,
)
from tabulaflow.agents.llm import ServiceTier, _build_base, make_model_settings, uses_openai_responses
from tabulaflow.agents.runtime import ProviderCredentials, _reset_agent_runtime_for_tests, set_provider_credentials


@pytest.fixture(autouse=True)
async def reset_runtime() -> AsyncIterator[None]:
    await _reset_agent_runtime_for_tests()
    yield
    await _reset_agent_runtime_for_tests()


def test_base_url_uses_explicit_value_then_moonshot_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOONSHOTAI_BASE_URL", KIMI_CODE_CHINA_BASE_URL)

    assert moonshotai_base_url("https://gateway.example/v1/") == "https://gateway.example/v1"
    assert moonshotai_base_url() == KIMI_CODE_CHINA_BASE_URL
    monkeypatch.delenv("MOONSHOTAI_BASE_URL")
    assert moonshotai_base_url() == MOONSHOTAI_DEFAULT_BASE_URL


def test_first_party_coding_endpoints_select_responses(monkeypatch: pytest.MonkeyPatch) -> None:
    assert is_kimi_code_endpoint(KIMI_CODE_GLOBAL_BASE_URL)
    assert is_kimi_code_endpoint(f"{KIMI_CODE_CHINA_BASE_URL}/")
    assert not is_kimi_code_endpoint(MOONSHOTAI_DEFAULT_BASE_URL)

    monkeypatch.setenv("MOONSHOTAI_BASE_URL", KIMI_CODE_GLOBAL_BASE_URL)
    assert is_kimi_code_endpoint()


def test_provider_uses_standard_moonshot_environment_and_responses_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOONSHOTAI_API_KEY", "sk-kimi-test")
    monkeypatch.setenv("MOONSHOTAI_BASE_URL", KIMI_CODE_CHINA_BASE_URL)

    model = build_kimi_code_model("k3.1-pro")

    assert isinstance(model, OpenAIResponsesModel)
    assert model.provider is not None
    assert model.provider.name == "moonshotai"
    assert model.base_url.rstrip("/") == KIMI_CODE_CHINA_BASE_URL
    assert model.model_name == "k3.1-pro"


def test_provider_requires_standard_moonshot_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOONSHOTAI_API_KEY", raising=False)

    with pytest.raises(UserError, match="MOONSHOTAI_API_KEY"):
        build_kimi_code_model("k3.1-pro", base_url=KIMI_CODE_GLOBAL_BASE_URL)


def test_kimi_reasoning_profile_maps_to_supported_efforts() -> None:
    profile = cast(OpenAIModelProfile, kimi_code_model_profile("k3.1-pro"))

    assert profile["supports_thinking"] is True
    assert profile["thinking_always_enabled"] is True
    assert profile["openai_reasoning_efforts"] == frozenset({"low", "high", "max"})
    assert profile["openai_responses_supports_max_reasoning_effort"] is True


def test_kimi_reasoning_profile_allows_non_pro_models_to_disable_thinking() -> None:
    profile = cast(OpenAIModelProfile, kimi_code_model_profile("k3"))

    assert profile["thinking_always_enabled"] is False
    assert profile["openai_reasoning_efforts"] == frozenset({"none", "low", "high", "max"})


def test_moonshot_factory_selects_transport_from_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOONSHOTAI_API_KEY", "sk-kimi-test")
    monkeypatch.setenv("MOONSHOTAI_BASE_URL", KIMI_CODE_GLOBAL_BASE_URL)

    assert isinstance(_build_base("moonshotai:k3.1-pro"), OpenAIResponsesModel)
    assert uses_openai_responses("moonshotai:k3.1-pro")
    assert make_model_settings(model="moonshotai:k3.1-pro", reasoning="high") == {"thinking": "high"}

    monkeypatch.setenv("MOONSHOTAI_BASE_URL", MOONSHOTAI_DEFAULT_BASE_URL)
    assert isinstance(_build_base("moonshotai:kimi-k3"), OpenAIChatModel)
    assert not uses_openai_responses("moonshotai:kimi-k3")


def test_selected_credentials_choose_kimi_endpoint_and_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOONSHOTAI_API_KEY", raising=False)
    monkeypatch.setenv("MOONSHOTAI_BASE_URL", MOONSHOTAI_DEFAULT_BASE_URL)
    set_provider_credentials(
        {"moonshotai": ProviderCredentials(api_key="sk-kimi-saved", base_url=KIMI_CODE_GLOBAL_BASE_URL)}
    )

    model = _build_base("moonshotai:k3.1-pro")

    assert isinstance(model, OpenAIResponsesModel)
    assert model.base_url.rstrip("/") == KIMI_CODE_GLOBAL_BASE_URL
    assert model.client.api_key == "sk-kimi-saved"


@pytest.mark.parametrize("tier", ["default", "priority"])
def test_kimi_subscription_omits_service_tier(monkeypatch: pytest.MonkeyPatch, tier: ServiceTier) -> None:
    monkeypatch.setenv("MOONSHOTAI_BASE_URL", KIMI_CODE_CHINA_BASE_URL)

    assert make_model_settings(model="moonshotai:k3.1-pro", reasoning="high", service_tier=tier) == {
        "thinking": "high",
    }
    assert make_model_settings(model="openai:gpt-5", service_tier=tier) == {"service_tier": tier}
