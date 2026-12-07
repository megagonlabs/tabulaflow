from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import httpx2
import pytest

import pydantic_ai.providers._oauth_provider as oauth_provider
from tabulaflow.app.credentials import ChatGPTAccount, ChatGPTAccountStore
from tabulaflow.app.model_catalog import CODEX_CLIENT_VERSION, ChatGPTDiscoveryResult, ChatGPTModelDiscovery

_Handler = Callable[[httpx2.Request], httpx2.Response]


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> Callable[[_Handler], list[httpx2.Request]]:
    def install(handler: _Handler) -> list[httpx2.Request]:
        seen: list[httpx2.Request] = []

        def record(request: httpx2.Request) -> httpx2.Response:
            seen.append(request)
            return handler(request)

        monkeypatch.setattr(
            oauth_provider,
            "create_async_httpx2_client",
            lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(record)),
        )
        return seen

    return install


def _discovery(tmp_path: Path) -> tuple[ChatGPTModelDiscovery, str]:
    store = ChatGPTAccountStore(tmp_path / "credentials.json")
    account = store.save(ChatGPTAccount(account_id="account-1", access_token="access", refresh_token="refresh"))
    return ChatGPTModelDiscovery(store, cache_dir=tmp_path / "models"), account.id


def _models(*models: dict[str, str]) -> httpx2.Response:
    return httpx2.Response(200, content=json.dumps({"models": list(models)}).encode())


async def test_discovery_lists_visible_models_and_remembers_them(
    tmp_path: Path, requests: Callable[[_Handler], list[httpx2.Request]]
) -> None:
    seen = requests(
        lambda request: _models(
            {"slug": "gpt-6-sol", "visibility": "list"},
            {"slug": "gpt-internal", "visibility": "hide"},
            {"slug": "gpt-6-luna"},
            {"slug": "gpt-6-sol", "visibility": "list"},
        )
    )
    discovery, account_id = _discovery(tmp_path)

    result = await discovery.discover(account_id)

    assert result == ChatGPTDiscoveryResult(("openai:gpt-6-sol", "openai:gpt-6-luna"))
    assert await discovery.saved(account_id) == result.models
    [request] = seen
    assert request.url.path == "/backend-api/codex/models"
    assert request.url.params["client_version"] == CODEX_CLIENT_VERSION
    assert request.headers["authorization"] == "Bearer access"
    assert request.headers["chatgpt-account-id"] == "account-1"


async def test_rejected_refresh_asks_to_sign_in_again_and_keeps_saved_models(
    tmp_path: Path, requests: Callable[[_Handler], list[httpx2.Request]]
) -> None:
    discovery, account_id = _discovery(tmp_path)
    requests(lambda request: _models({"slug": "gpt-6-sol"}))
    await discovery.discover(account_id)

    def expired(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/models"):
            return httpx2.Response(401)
        return httpx2.Response(400, json={"error": "invalid_grant"})

    requests(expired)

    assert await discovery.discover(account_id) == ChatGPTDiscoveryResult(error="sign-in expired — sign in again")
    assert await discovery.saved(account_id) == ("openai:gpt-6-sol",)


async def test_removed_account_is_reported_without_a_request(
    tmp_path: Path, requests: Callable[[_Handler], list[httpx2.Request]]
) -> None:
    seen = requests(lambda request: _models({"slug": "gpt-6-sol"}))
    discovery = ChatGPTModelDiscovery(ChatGPTAccountStore(tmp_path / "credentials.json"), cache_dir=tmp_path)

    result = await discovery.discover("removed")

    assert result == ChatGPTDiscoveryResult(error="account is no longer saved — sign in again")
    assert seen == []


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx2.Response(500), "ChatGPT returned HTTP 500"),
        (httpx2.Response(200, content=b"not json"), "unexpected model list from ChatGPT"),
        (_models({"slug": "gpt-internal", "visibility": "hide"}), "no models available"),
    ],
)
async def test_failed_discovery_is_reported(
    tmp_path: Path,
    requests: Callable[[_Handler], list[httpx2.Request]],
    response: httpx2.Response,
    error: str,
) -> None:
    requests(lambda request: response)
    discovery, account_id = _discovery(tmp_path)

    assert await discovery.discover(account_id) == ChatGPTDiscoveryResult(error=error)
    assert await discovery.saved(account_id) is None
