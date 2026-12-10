from __future__ import annotations

from collections.abc import Callable

import httpx2
import pytest

import pydantic_ai.providers._oauth_provider as oauth_provider

_Handler = Callable[[httpx2.Request], httpx2.Response]


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> Callable[[_Handler], list[httpx2.Request]]:
    """Answer ChatGPT (Codex backend) requests with a handler, recording each request."""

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
