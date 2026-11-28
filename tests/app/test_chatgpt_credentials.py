from __future__ import annotations

import json
from pathlib import Path

import pytest

from tabulaflow.agents.chatgpt import ChatGPTCredential
from tabulaflow.app.config import (
    OPENAI_DEFAULT_LLM_CONFIG,
    AppConfig,
    ChatGPTPreference,
    InvalidAppConfigError,
    load_app_config,
    resolve_llm_config,
    save_app_config,
)
from tabulaflow.app.credentials import APIKeyStore, ChatGPTCredentialStore, InvalidCredentialStoreError


def _credential(credential_id: str, *, subject: str = "subject-1") -> ChatGPTCredential:
    return ChatGPTCredential(
        id=credential_id,
        issuer="https://auth.openai.com",
        subject=subject,
        client_id=f"client-{credential_id}",
        ext_agent_host_id="urn:uuid:host-1",
        email="same@example.com",
        id_token="id-token",
        access_token="access-token",
        refresh_token="refresh-token",
        expires_at=5000,
        scopes=("offline_access", "resource.invoke", "chatgpt.tokens.use.direct"),
        saved_at=1000,
    )


def test_chatgpt_preference_and_host_id_round_trip(tmp_path: Path) -> None:
    path = str(tmp_path / "app_config.json")
    preference = ChatGPTPreference(source="chatgpt", credential_id="credential-1")
    config = AppConfig(
        connection_preferences={"openai": preference},
        chatgpt_host_id="urn:uuid:host-1",
    )

    save_app_config(config, path)

    assert load_app_config(path) == config
    assert json.loads(Path(path).read_text())["connection_preferences"] == {
        "openai": {"source": "chatgpt", "credential_id": "credential-1"}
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
    config = AppConfig(
        connection_preferences={"openai": ChatGPTPreference(source="chatgpt", credential_id="credential-1")}
    )

    resolved = resolve_llm_config(config)

    assert resolved.config == OPENAI_DEFAULT_LLM_CONFIG
    assert resolved.automatic_env is None


def test_flat_credentials_are_rejected_without_migration(tmp_path: Path) -> None:
    path = tmp_path / "credentials.json"
    contents = '{"OPENAI_API_KEY": "saved-key"}'
    path.write_text(contents)
    keys = APIKeyStore(path)
    accounts = ChatGPTCredentialStore(path)

    with pytest.raises(InvalidCredentialStoreError, match="credentials.json"):
        keys.load()
    with pytest.raises(InvalidCredentialStoreError, match="credentials.json"):
        accounts.save(_credential("credential-1"))

    assert path.read_text() == contents


def test_same_email_connections_are_deduplicated_and_different_emails_remain(tmp_path: Path) -> None:
    store = ChatGPTCredentialStore(tmp_path / "credentials.json")
    store.save(_credential("credential-1", subject="subject-1"))

    saved = store.save(_credential("credential-2", subject="subject-2"))
    other = store.save(
        _credential("credential-3", subject="subject-3").model_copy(update={"email": "other@example.com"})
    )

    assert saved.id == "credential-1"
    assert saved.subject == "subject-2"
    assert store.get("credential-1") == saved
    assert store.get("credential-2") is None
    assert {account.id for account in store.list()} == {"credential-1", other.id}


async def test_startup_restores_saved_chatgpt_account(tmp_path: Path) -> None:
    from tabulaflow.agents.runtime import _reset_agent_runtime_for_tests, get_chatgpt_auth
    from tabulaflow.app.main import _restore_chatgpt_auth

    await _reset_agent_runtime_for_tests()
    try:
        store = ChatGPTCredentialStore(tmp_path / "credentials.json")
        credential = _credential("credential-1")
        store.save(credential)

        _restore_chatgpt_auth(
            {"openai": ChatGPTPreference(source="chatgpt", credential_id=credential.id)},
            store,
        )

        active = get_chatgpt_auth()
        assert active is not None and active.credential == credential
    finally:
        await _reset_agent_runtime_for_tests()
