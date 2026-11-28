from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic_ai.models.openai import OpenAIResponsesModel

from tabulaflow.agents.chatgpt import ChatGPTAuth, ChatGPTCredential, build_chatgpt_model
from tabulaflow.agents.llm import _build_base
from tabulaflow.agents.runtime import _reset_agent_runtime_for_tests, set_chatgpt_auth
from tabulaflow.app.credentials import ChatGPTCredentialStore


@pytest.fixture(autouse=True)
async def reset_runtime() -> AsyncIterator[None]:
    await _reset_agent_runtime_for_tests()
    yield
    await _reset_agent_runtime_for_tests()


def _credential(**updates: object) -> ChatGPTCredential:
    values = {
        "id": "credential-1",
        "issuer": "https://auth.openai.com",
        "subject": "subject-1",
        "client_id": "oaiapp_test",
        "ext_agent_host_id": "urn:uuid:host-1",
        "email": "user@example.com",
        "id_token": "id-token",
        "access_token": "access-old",
        "refresh_token": "refresh-old",
        "expires_at": 1001,
        "scopes": ("offline_access", "resource.invoke", "chatgpt.tokens.use.direct"),
        "saved_at": 900,
    }
    values.update(updates)
    return ChatGPTCredential.model_validate(values)


async def test_expired_token_refreshes_once_and_persists_rotating_credentials(tmp_path: Path) -> None:
    store = ChatGPTCredentialStore(tmp_path / "credentials.json")
    store.save(_credential())
    requests: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://auth.openai.com/api/accounts/oauth/token"
        requests.append(parse_qs(request.content.decode()))
        return httpx.Response(
            200,
            json={
                "access_token": "access-new",
                "refresh_token": "refresh-new",
                "expires_in": 3600,
                "scope": "offline_access resource.invoke chatgpt.tokens.use.direct",
            },
        )

    def client_factory() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    credential = store.get("credential-1")
    assert credential is not None
    auth = ChatGPTAuth(credential, store, client_factory=client_factory, clock=lambda: 1000)

    tokens = await asyncio.gather(auth.access_token(), auth.access_token())

    assert list(tokens) == ["access-new", "access-new"]
    assert len(requests) == 1
    assert requests[0]["grant_type"] == ["refresh_token"]
    assert requests[0]["client_id"] == ["oaiapp_test"]
    assert requests[0]["refresh_token"] == ["refresh-old"]
    assert requests[0]["resource"] == ["https://api.openai.com/v1"]
    saved = store.get("credential-1")
    assert saved is not None
    assert saved.access_token == "access-new"
    assert saved.refresh_token == "refresh-new"
    assert saved.expires_at == 4600
    assert saved.saved_at == 1000


async def test_model_discovery_uses_account_token_and_visible_server_order(tmp_path: Path) -> None:
    store = ChatGPTCredentialStore(tmp_path / "credentials.json")
    credential = _credential(expires_at=5000)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer access-old"
        return httpx.Response(
            200,
            json={
                "models": [
                    {"slug": "gpt-hidden", "display_name": "Hidden", "visibility": "hidden"},
                    {"slug": "gpt-main", "display_name": "GPT Main", "visibility": "list"},
                    {"slug": "gpt-fast", "display_name": "", "visibility": "list"},
                ]
            },
        )

    auth = ChatGPTAuth(
        credential,
        store,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        clock=lambda: 1000,
    )

    models = await auth.models()

    assert [model.slug for model in models] == ["gpt-main", "gpt-fast"]


def test_chatgpt_model_profile_requires_streaming_and_disables_storage(tmp_path: Path) -> None:
    store = ChatGPTCredentialStore(tmp_path / "credentials.json")
    auth = ChatGPTAuth(_credential(expires_at=5000), store, clock=lambda: 1000)

    model = cast(OpenAIResponsesModel, build_chatgpt_model("gpt-test", auth))

    assert model.profile["openai_responses_requires_streaming"] is True
    assert model.profile["openai_responses_requires_store_false"] is True
    assert model.profile["openai_responses_supports_websocket"] is False
    assert model.profile["openai_supports_batch_api"] is False


def test_openai_model_factory_uses_active_chatgpt_auth(tmp_path: Path) -> None:
    store = ChatGPTCredentialStore(tmp_path / "credentials.json")
    auth = ChatGPTAuth(_credential(expires_at=5000), store, clock=lambda: 1000)
    set_chatgpt_auth(auth)

    model = cast(OpenAIResponsesModel, _build_base("openai:gpt-test"))

    assert model.profile["openai_responses_requires_store_false"] is True


async def test_http_auth_hook_uses_current_access_token(tmp_path: Path) -> None:
    import httpx2

    from tabulaflow.agents.chatgpt import _ChatGPTBearerAuth

    store = ChatGPTCredentialStore(tmp_path / "credentials.json")
    auth = ChatGPTAuth(_credential(expires_at=5000), store, clock=lambda: 1000)

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["authorization"] == "Bearer access-old"
        return httpx2.Response(200, json={"ok": True})

    async with httpx2.AsyncClient(
        auth=_ChatGPTBearerAuth(auth),
        transport=httpx2.MockTransport(handler),
    ) as client:
        response = await client.get("https://api.openai.com/v1/models")

    assert response.status_code == 200


def test_chatgpt_placeholder_is_not_reported_as_api_key(tmp_path: Path) -> None:
    from tabulaflow.agents.chat.session import ChatSession

    store = ChatGPTCredentialStore(tmp_path / "credentials.json")
    auth = ChatGPTAuth(_credential(expires_at=5000), store, clock=lambda: 1000)
    model = build_chatgpt_model("gpt-test", auth)

    assert ChatSession._api_key_from_model(model) is None
