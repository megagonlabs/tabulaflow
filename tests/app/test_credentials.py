from __future__ import annotations

import json
import os
import stat
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from tabulaflow.agents.runtime import ProviderCredentials, _reset_agent_runtime_for_tests, provider_credentials
from tabulaflow.app.config import APIKeyPreference, EndpointConnection
from tabulaflow.app.credentials import APIKeyStore, InvalidCredentialStoreError, activate_connections


@pytest.fixture(autouse=True)
async def _isolated_runtime() -> AsyncIterator[None]:
    await _reset_agent_runtime_for_tests()
    yield
    await _reset_agent_runtime_for_tests()


def test_missing_store_is_empty(tmp_path: Path) -> None:
    assert APIKeyStore(tmp_path / "credentials.json").load() == {}


def test_store_round_trip_uses_owner_only_file_and_atomic_replace(tmp_path: Path) -> None:
    path = tmp_path / "credentials.json"
    store = APIKeyStore(path)
    store.save("OPENAI_API_KEY", "sk-first")
    store.save("ANTHROPIC_API_KEY", "sk-second")

    assert store.load() == {"OPENAI_API_KEY": "sk-first", "ANTHROPIC_API_KEY": "sk-second"}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(tmp_path.glob(".credentials.json.*"))


def test_invalid_store_error_does_not_expose_contents(tmp_path: Path) -> None:
    path = tmp_path / "credentials.json"
    store = APIKeyStore(path)
    store.save("ANTHROPIC_API_KEY", "saved")

    path.write_text('{"OPENAI_API_KEY": 123}')
    with pytest.raises(InvalidCredentialStoreError) as error:
        store.load()
    assert "secret-value" not in str(error.value)
    assert "credentials.json" in str(error.value)

    path.write_text("not json")
    with pytest.raises(InvalidCredentialStoreError):
        store.load()


def test_saved_keys_fill_only_missing_environment_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = APIKeyStore(tmp_path / "credentials.json")
    store.save("OPENAI_API_KEY", "saved-openai")
    store.save("ANTHROPIC_API_KEY", "saved-anthropic")
    monkeypatch.setenv("OPENAI_API_KEY", "environment-openai")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    activate_connections({}, {}, store)

    assert provider_credentials() == {"anthropic": ProviderCredentials(api_key="saved-anthropic")}
    assert os.environ["OPENAI_API_KEY"] == "environment-openai"
    assert "ANTHROPIC_API_KEY" not in os.environ


def test_preferred_saved_key_overrides_environment_without_modifying_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = APIKeyStore(tmp_path / "credentials.json")
    store.save("OPENAI_API_KEY", "saved-openai")
    monkeypatch.setenv("OPENAI_API_KEY", "environment-openai")
    preferences = {"openai": APIKeyPreference(source="saved", variable="OPENAI_API_KEY")}

    activate_connections(preferences, {}, store)

    assert provider_credentials() == {"openai": ProviderCredentials(api_key="saved-openai")}
    assert os.environ["OPENAI_API_KEY"] == "environment-openai"


def test_explicit_environment_key_is_not_replaced_by_saved_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = APIKeyStore(tmp_path / "credentials.json")
    store.save("OPENAI_API_KEY", "saved-openai")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    preferences = {"openai": APIKeyPreference(source="environment", variable="OPENAI_API_KEY")}

    activate_connections(preferences, {}, store)

    assert provider_credentials() == {}


def test_saved_endpoint_and_key_serve_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = APIKeyStore(tmp_path / "credentials.json")
    store.save("MOONSHOTAI_API_KEY", "saved-key")
    monkeypatch.setenv("MOONSHOTAI_API_KEY", "environment-key")
    monkeypatch.setenv("MOONSHOTAI_BASE_URL", "https://api.kimi.ai/coding/v1")
    preferences = {"moonshotai": APIKeyPreference(source="saved", variable="MOONSHOTAI_API_KEY")}
    endpoints = {
        "moonshotai": EndpointConnection(base_url="https://api.kimi.com/coding/v1"),
        "openai": EndpointConnection(base_url="https://environment.example/v1", source="environment"),
    }

    activate_connections(preferences, endpoints, store)

    assert provider_credentials() == {
        "moonshotai": ProviderCredentials(api_key="saved-key", base_url="https://api.kimi.com/coding/v1")
    }
    assert os.environ["MOONSHOTAI_BASE_URL"] == "https://api.kimi.ai/coding/v1"


@pytest.mark.parametrize(("saved_key", "expected_key"), [("saved-key", "saved-key"), (None, "api-key-not-set")])
def test_saved_vllm_endpoint_never_uses_environment_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved_key: str | None, expected_key: str
) -> None:
    store = APIKeyStore(tmp_path / "credentials.json")
    preferences = {}
    if saved_key is not None:
        store.save("VLLM_API_KEY", saved_key)
        preferences["vllm"] = APIKeyPreference(source="saved", variable="VLLM_API_KEY")
    monkeypatch.setenv("VLLM_API_KEY", "environment-key")

    activate_connections(preferences, {"vllm": EndpointConnection(base_url="http://saved:8000/v1")}, store)

    assert provider_credentials() == {
        "vllm": ProviderCredentials(api_key=expected_key, base_url="http://saved:8000/v1")
    }
    assert os.environ["VLLM_API_KEY"] == "environment-key"


def test_saved_store_uses_versioned_api_key_namespace(tmp_path: Path) -> None:
    path = tmp_path / "credentials.json"
    APIKeyStore(path).save("OPENAI_API_KEY", "sk-test")
    assert json.loads(path.read_text()) == {
        "schema_version": 2,
        "api_keys": {"OPENAI_API_KEY": "sk-test"},
        "chatgpt_accounts": {},
    }
