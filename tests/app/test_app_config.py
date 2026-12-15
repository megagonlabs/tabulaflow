from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from pydantic_ai.models import infer_model

from tabulaflow.agents.llm import _build_base
from tabulaflow.agents.runtime import ProviderCredentials, _reset_agent_runtime_for_tests, set_provider_credentials
from tabulaflow.app.config import (
    SUBAGENT_AUTO,
    APIKeyPreference,
    ChatGPTPreference,
    EndpointConnection,
    InvalidAppConfigError,
    LLMConfig,
    LLMRoleConfig,
    SubagentConfig,
    AppConfig,
    _SUBAGENT_PARTNERS,
    fanout_concurrency_for_rpm,
    load_app_config,
    model_supports_apply_patch,
    save_app_config,
)
from tabulaflow.app.model_catalog import MODEL_CATALOG_BUNDLED_PATH, _BundledCatalog
from tabulaflow.app.providers import PROVIDER_SPECS, ProviderSpec, provider_recommendations


def _config() -> LLMConfig:
    return LLMConfig(
        main=LLMRoleConfig(model="together:owner/main", effort="high"),
        subagent=SubagentConfig(model="together:owner/fast", effort="low"),
    )


def test_default_config_is_unset() -> None:
    assert AppConfig().llm is None


@pytest.mark.parametrize(
    ("main", "subagent"),
    [
        ("anthropic:claude-fable-5-2", "anthropic:claude-sonnet-5-5"),
        ("anthropic:claude-opus-5-5", "anthropic:claude-sonnet-5-5"),
        ("openai:gpt-6.2-astra", "openai:gpt-6-luna"),
        ("openai:gpt-6.2-sol", "openai:gpt-6-luna"),
        ("openai:gpt-5.6-sol", "openai:gpt-5.6-luna"),
        ("openai:gpt-6-luna", "openai:gpt-6-luna"),
        ("vllm:Qwen/Qwen3-8B", "vllm:Qwen/Qwen3-8B"),
    ],
)
def test_automatic_subagent_uses_the_main_models_partner_or_the_main_model(main: str, subagent: str) -> None:
    assert LLMConfig(main=LLMRoleConfig(model=main)).subagent_model == subagent


def _bundled_catalog() -> set[str]:
    return {model.id for model in _BundledCatalog.model_validate_json(MODEL_CATALOG_BUNDLED_PATH.read_text()).models}


def test_automatic_subagent_partners_are_catalog_models_of_the_same_provider() -> None:
    catalog = _bundled_catalog()
    for main, partner in _SUBAGENT_PARTNERS.items():
        assert {main, partner} <= catalog
        assert main.partition(":")[0] == partner.partition(":")[0]


@pytest.mark.parametrize("provider", PROVIDER_SPECS, ids=lambda p: p.id)
def test_picker_provider_model_can_be_built(provider: ProviderSpec, monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in provider.api_key_vars:
        monkeypatch.setenv(variable, "test-key")
    extra_env = {
        "azure": {
            "AZURE_OPENAI_API_KEY": "test-key",
            "AZURE_OPENAI_ENDPOINT": "https://azure.example",
            "OPENAI_API_VERSION": "2025-01-01-preview",
        },
        "bedrock": {"AWS_BEARER_TOKEN_BEDROCK": "test-key", "AWS_DEFAULT_REGION": "us-east-1"},
        "github-copilot": {"GITHUB_COPILOT_API_KEY": "test-key"},
        "google-cloud": {"GOOGLE_API_KEY": "test-key"},
        "ollama": {"OLLAMA_BASE_URL": "http://127.0.0.1:11434/v1"},
        "snowflake": {"SNOWFLAKE_ACCOUNT": "test-account", "SNOWFLAKE_TOKEN": "test-key"},
        "vercel": {"VERCEL_AI_GATEWAY_API_KEY": "test-key"},
        "vllm": {"VLLM_BASE_URL": "http://127.0.0.1:8000/v1"},
    }
    for variable, value in extra_env.get(provider.id, {}).items():
        monkeypatch.setenv(variable, value)
    if provider.id == "google-cloud":
        monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    model_name = "openai/some-model" if provider.id == "openrouter" else "some-model"
    infer_model(f"{provider.id}:{model_name}")


@pytest.mark.parametrize("provider", [provider for provider in PROVIDER_SPECS if provider.featured], ids=lambda p: p.id)
def test_recommended_models_are_offered_by_their_connection(provider: ProviderSpec) -> None:
    catalog = _bundled_catalog()
    for connection in (None, *provider.connections):
        offered = catalog if connection is None or connection.uses_model_catalog else set(connection.models)
        assert set(provider_recommendations(provider, connection)) <= offered


@pytest.fixture
async def agent_runtime() -> AsyncIterator[None]:
    await _reset_agent_runtime_for_tests()
    yield
    await _reset_agent_runtime_for_tests()


@pytest.mark.usefixtures("agent_runtime")
@pytest.mark.parametrize("provider", [provider for provider in PROVIDER_SPECS if provider.featured], ids=lambda p: p.id)
def test_recommended_and_partner_models_accept_reasoning_effort(provider: ProviderSpec) -> None:
    partners = {model for pair in _SUBAGENT_PARTNERS.items() for model in pair if model.startswith(f"{provider.id}:")}
    for connection in (None, *provider.connections):
        base_url = connection.base_url if connection is not None else None
        set_provider_credentials({provider.id: ProviderCredentials(api_key="test-key", base_url=base_url)})
        models = set(provider_recommendations(provider, connection))
        if connection is None or connection.uses_model_catalog:
            models |= partners
        for model in models:
            assert _build_base(model).profile.get("supports_thinking"), model


def test_chosen_subagent_model_is_kept() -> None:
    assert _config().subagent_model == "together:owner/fast"


def test_runtime_config_resolves_and_routes_the_automatic_subagent() -> None:
    config = AppConfig(
        llm=LLMConfig(main=LLMRoleConfig(model="openai:gpt-5.6-sol")),
        connection_preferences={"openai": ChatGPTPreference(source="chatgpt", credential_id="account-1")},
    )
    runtime = config.runtime_config
    assert runtime is not None
    assert runtime.subagent.model == "openai-codex:gpt-5.6-luna"


def test_only_the_subagent_model_can_be_automatic() -> None:
    assert SubagentConfig().model == SUBAGENT_AUTO
    with pytest.raises(ValueError, match="provider:model"):
        LLMRoleConfig(model=SUBAGENT_AUTO)


def test_resolved_config_exposes_effective_request_rate() -> None:
    assert AppConfig(llm=None).requests_per_minute == 300
    config = _config().model_copy(update={"requests_per_minute": 1500})
    assert AppConfig(llm=config).requests_per_minute == 1500


@pytest.mark.parametrize(
    ("rpm", "expected"),
    [(300, 50), (600, 100), (1500, 250), (3000, 500), (6000, 1000)],
)
def test_fanout_concurrency_tracks_ten_seconds_of_requests(rpm: int, expected: int) -> None:
    assert fanout_concurrency_for_rpm(rpm) == expected


def test_model_identifier_must_be_provider_qualified() -> None:
    with pytest.raises(ValueError, match="provider:model"):
        LLMRoleConfig(model="gpt-5")
    assert LLMRoleConfig(model=" openai:gpt-5 ").model == "openai:gpt-5"


def test_explicit_config_round_trip(tmp_path: Path) -> None:
    path = str(tmp_path / "app_config.json")
    config = AppConfig(llm=_config())
    save_app_config(config, path)
    assert load_app_config(path) == config
    saved = json.loads(Path(path).read_text())
    assert saved["llm"]["main"] == {"model": "together:owner/main", "effort": "high"}


def test_credential_preference_round_trip(tmp_path: Path) -> None:
    path = str(tmp_path / "app_config.json")
    preference = APIKeyPreference(source="saved", variable="OPENAI_API_KEY")
    config = AppConfig(connection_preferences={"openai": preference})

    save_app_config(config, path)

    assert load_app_config(path) == config
    assert json.loads(Path(path).read_text())["connection_preferences"] == {
        "openai": {"source": "saved", "variable": "OPENAI_API_KEY"}
    }


def test_endpoint_connection_round_trip_and_normalization(tmp_path: Path) -> None:
    path = str(tmp_path / "app_config.json")
    connection = EndpointConnection(base_url="localhost:8000/v1/", source="saved")
    config = AppConfig(endpoint_connections={"vllm": connection})

    save_app_config(config, path)

    assert connection.base_url == "http://localhost:8000/v1"
    assert load_app_config(path) == config
    assert json.loads(Path(path).read_text())["endpoint_connections"] == {
        "vllm": {"base_url": "http://localhost:8000/v1", "source": "saved"}
    }


@pytest.mark.parametrize("url", ["", "ftp://localhost:8000", "http://localhost:8000/v1?key=secret"])
def test_endpoint_connection_rejects_invalid_urls(url: str) -> None:
    with pytest.raises(ValueError):
        EndpointConnection(base_url=url)


def test_old_reasoning_field_is_rejected() -> None:
    with pytest.raises(ValueError, match="reasoning"):
        AppConfig.model_validate(
            {"llm": {"main": {"model": "test", "reasoning": "high"}, "subagent": {"model": "test"}}}
        )


def test_switching_the_model_off_keeps_its_settings(tmp_path: Path) -> None:
    path = str(tmp_path / "app_config.json")
    save_app_config(AppConfig(llm=_config(), llm_enabled=False), path)
    loaded = load_app_config(path)
    assert loaded == AppConfig(llm=_config(), llm_enabled=False)
    assert loaded.llm_config is None


def test_earlier_llm_off_loads_as_off_without_model_settings(tmp_path: Path) -> None:
    path = tmp_path / "app_config.json"
    path.write_text(json.dumps({"llm": "off"}))
    assert load_app_config(str(path)) == AppConfig(llm_enabled=False)


def test_missing_file_returns_defaults(tmp_path: Path) -> None:
    assert load_app_config(str(tmp_path / "missing.json")) == AppConfig()


def test_invalid_or_old_config_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "app_config.json"
    path.write_text(json.dumps({"llm_preset": "OpenAI balanced"}))
    with pytest.raises(InvalidAppConfigError, match="llm_preset"):
        load_app_config(str(path))


def test_invalid_config_gets_a_concise_validation_error(tmp_path: Path) -> None:
    path = tmp_path / "app_config.json"
    path.write_text(
        json.dumps(
            {
                "llm": {
                    "main": {"model": "openai:gpt-5", "reasoning": "high"},
                    "subagent": {"model": "openai:gpt-5-mini", "reasoning": "medium"},
                }
            }
        )
    )

    with pytest.raises(InvalidAppConfigError) as exc_info:
        load_app_config(str(path))

    assert str(exc_info.value) == (
        f"Invalid app configuration: {path}\n"
        "llm.main.reasoning: Extra inputs are not permitted. Fix or delete the file."
    )


def test_llm_config_is_set_only_for_connected_models() -> None:
    config = _config()
    assert AppConfig(llm=config).llm_config == config
    assert AppConfig(llm=config, llm_enabled=False).llm_config is None
    assert AppConfig().llm_config is None
    assert AppConfig().requests_per_minute == 300


@pytest.mark.parametrize(
    ("model", "supported"),
    [
        ("openai:gpt-5.6-sol", True),
        ("openai-responses:gpt-5.6-sol", True),
        ("openai:gpt-5", True),
        ("anthropic:claude-opus-5", False),
    ],
)
def test_apply_patch_support(model: str, supported: bool) -> None:
    assert model_supports_apply_patch(model) is supported
