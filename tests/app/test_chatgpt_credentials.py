from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic_ai.providers.openai_codex import OpenAICodexCredentials

from tabulaflow.app.config import (
    OPENAI_DEFAULT_LLM_CONFIG,
    AppConfig,
    ChatGPTPreference,
    ConnectionPreference,
    InvalidAppConfigError,
    ResolvedLLMConfig,
    load_app_config,
    resolve_llm_config,
    runtime_model,
    save_app_config,
)
from tabulaflow.app.credentials import (
    APIKeyStore,
    ChatGPTAccount,
    ChatGPTAccountMissingError,
    ChatGPTAccountStore,
    InvalidCredentialStoreError,
    SavedChatGPTAccount,
)

_CHATGPT: dict[str, ConnectionPreference] = {"openai": ChatGPTPreference(source="chatgpt", credential_id="account-1")}


def _account(account_id: str = "account-1", *, email: str | None = "same@example.com") -> ChatGPTAccount:
    return ChatGPTAccount(
        account_id=account_id,
        email=email,
        access_token=f"access-{account_id}",
        refresh_token=f"refresh-{account_id}",
    )


def test_chatgpt_preference_round_trips(tmp_path: Path) -> None:
    path = str(tmp_path / "app_config.json")
    config = AppConfig(connection_preferences=_CHATGPT)

    save_app_config(config, path)

    assert load_app_config(path) == config
    assert json.loads(Path(path).read_text())["connection_preferences"] == {
        "openai": {"source": "chatgpt", "credential_id": "account-1"}
    }


def test_legacy_credential_preferences_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "app_config.json"
    contents = json.dumps(
        {"credential_preferences": {"openai": {"source": "saved", "variable": "OPENAI_API_KEY"}}}
    )
    path.write_text(contents)

    with pytest.raises(InvalidAppConfigError, match="credential_preferences"):
        load_app_config(str(path))

    assert path.read_text() == contents


def test_chatgpt_preference_overrides_environment_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "environment-key")

    resolved = resolve_llm_config(AppConfig(connection_preferences=_CHATGPT))

    assert resolved.config == OPENAI_DEFAULT_LLM_CONFIG
    assert resolved.automatic_env is None


@pytest.mark.parametrize(
    ("model", "preferences", "expected"),
    [
        ("openai:gpt-5.6-sol", _CHATGPT, "openai-codex:gpt-5.6-sol"),
        ("openai:gpt-5.6-sol", {}, "openai:gpt-5.6-sol"),
        ("anthropic:claude-sonnet-5", _CHATGPT, "anthropic:claude-sonnet-5"),
    ],
)
def test_runtime_model_routes_openai_models_through_the_chatgpt_subscription(
    model: str, preferences: dict[str, ConnectionPreference], expected: str
) -> None:
    assert runtime_model(model, preferences) == expected


def test_runtime_config_routes_both_roles_and_keeps_the_saved_selection() -> None:
    config = OPENAI_DEFAULT_LLM_CONFIG.model_copy(deep=True)
    resolved = ResolvedLLMConfig(config, config, connection_preferences=_CHATGPT)

    runtime = resolved.runtime_config

    assert runtime is not None
    assert runtime.main.model == "openai-codex:gpt-5.6-sol"
    assert runtime.subagent.model == "openai-codex:gpt-5.6-luna"
    assert resolved.config == OPENAI_DEFAULT_LLM_CONFIG


def test_flat_credentials_are_rejected_without_migration(tmp_path: Path) -> None:
    path = tmp_path / "credentials.json"
    contents = '{"OPENAI_API_KEY": "saved-key"}'
    path.write_text(contents)

    with pytest.raises(InvalidCredentialStoreError, match="credentials.json"):
        APIKeyStore(path).load()
    with pytest.raises(InvalidCredentialStoreError, match="credentials.json"):
        ChatGPTAccountStore(path).save(_account())

    assert path.read_text() == contents


def test_same_email_accounts_are_deduplicated_and_different_emails_remain(tmp_path: Path) -> None:
    store = ChatGPTAccountStore(tmp_path / "credentials.json")
    first = store.save(_account("account-1"))

    replaced = store.save(_account("account-2"))
    other = store.save(_account("account-3", email="other@example.com"))

    assert replaced.id == first.id
    assert store.get(first.id) == replaced
    assert {account.id for account in store.list()} == {first.id, other.id}


def test_accounts_without_email_are_deduplicated_by_account_id(tmp_path: Path) -> None:
    store = ChatGPTAccountStore(tmp_path / "credentials.json")
    first = store.save(_account(email=None))

    replaced = store.save(_account(email=None))

    assert replaced.id == first.id
    assert len(store.list()) == 1


async def test_saved_account_serves_and_persists_rotated_credentials(tmp_path: Path) -> None:
    store = ChatGPTAccountStore(tmp_path / "credentials.json")
    account = store.save(_account())
    source = SavedChatGPTAccount(store, account.id)

    assert await source.load() == OpenAICodexCredentials(
        access_token="access-account-1", refresh_token="refresh-account-1", account_id="account-1"
    )

    rotated = OpenAICodexCredentials(access_token="new-access", refresh_token="new-refresh", account_id="account-1")
    await source.save(rotated)

    assert await source.load() == rotated
    assert store.get(account.id) == account.model_copy(
        update={"access_token": "new-access", "refresh_token": "new-refresh"}
    )


async def test_removed_account_asks_to_sign_in_again(tmp_path: Path) -> None:
    source = SavedChatGPTAccount(ChatGPTAccountStore(tmp_path / "credentials.json"), "removed")

    with pytest.raises(ChatGPTAccountMissingError, match="Sign in again"):
        await source.load()


async def test_startup_serves_the_selected_account_to_subscription_models(tmp_path: Path) -> None:
    from tabulaflow.agents.runtime import _get_agent_runtime, _reset_agent_runtime_for_tests
    from tabulaflow.app.credentials import APIKeyStore, activate_connections

    await _reset_agent_runtime_for_tests()
    try:
        store = ChatGPTAccountStore(tmp_path / "credentials.json")
        account = store.save(_account())

        preferences = {"openai": ChatGPTPreference(source="chatgpt", credential_id=account.id)}
        activate_connections(preferences, {}, APIKeyStore(store.path))
        source = _get_agent_runtime().openai_codex_credentials()
        assert source is not None
        assert (await source.load()).access_token == account.access_token

        activate_connections({}, {}, APIKeyStore(store.path))
        assert _get_agent_runtime().openai_codex_credentials() is None
    finally:
        await _reset_agent_runtime_for_tests()
