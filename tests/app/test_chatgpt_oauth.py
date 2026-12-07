from __future__ import annotations

import asyncio
import base64
import json
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from pydantic_ai.providers.openai_codex import (
    CredentialsRefreshError,
    OpenAICodexCredentials,
    OpenAICodexOAuthFlow,
)

from tabulaflow.app.chatgpt_oauth import ChatGPTError, ChatGPTLoginSession, ChatGPTOAuth


def _access_token(claims: dict[str, Any]) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"header.{payload}.signature"


class _Flow(OpenAICodexOAuthFlow):
    def __init__(self, *, access_token: str = "", error: Exception | None = None) -> None:
        super().__init__()
        self.access_token = access_token or _access_token(
            {"https://api.openai.com/profile": {"email": "user@example.com"}}
        )
        self.error = error
        self.codes: list[str] = []

    async def exchange_code(self, code: str) -> OpenAICodexCredentials:
        self.codes.append(code)
        if self.error is not None:
            raise self.error
        return OpenAICodexCredentials(access_token=self.access_token, refresh_token="refresh", account_id="account-1")


async def _start(flow: _Flow) -> tuple[ChatGPTLoginSession, dict[str, list[str]]]:
    authorization: dict[str, list[str]] = {}

    async def opener(url: str) -> None:
        authorization.update(parse_qs(urlsplit(url).query))

    session = await ChatGPTOAuth(flow_factory=lambda: flow, opener=opener).start()
    return session, authorization


def _callback(**parameters: str) -> str:
    return f"http://localhost:1455/auth/callback?{urlencode(parameters)}"


async def test_manual_callback_exchanges_code_for_the_signed_in_account() -> None:
    flow = _Flow()
    session, authorization = await _start(flow)
    try:
        assert authorization["redirect_uri"] == ["http://localhost:1455/auth/callback"]
        session.submit(_callback(code="authorization-code", state=authorization["state"][0]))
        account = await session.wait()
    finally:
        await session.close()

    assert flow.codes == ["authorization-code"]
    assert (account.account_id, account.email, account.refresh_token) == ("account-1", "user@example.com", "refresh")
    assert account.access_token == flow.access_token


async def test_loopback_callback_completes_sign_in() -> None:
    flow = _Flow()
    session, authorization = await _start(flow)
    try:
        try:
            reader, writer = await asyncio.open_connection("localhost", 1455)
        except OSError:
            pytest.skip("the sign-in callback port is in use")
        query = urlencode({"code": "authorization-code", "state": authorization["state"][0]})
        writer.write(f"GET /auth/callback?{query} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
        await writer.drain()
        response = await reader.read()
        writer.close()
        account = await session.wait()
    finally:
        await session.close()

    assert b"Authorization received" in response
    assert account.account_id == "account-1"


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:1456/auth/callback?code=c&state=s",
        "http://example.com:1455/auth/callback?code=c&state=s",
        "https://localhost:1455/auth/callback?code=c&state=s",
        "http://localhost:1455/other?code=c&state=s",
        "not a url",
    ],
)
async def test_manual_callback_rejects_other_urls(url: str) -> None:
    session, _ = await _start(_Flow())
    try:
        with pytest.raises(ChatGPTError, match="full redirect URL"):
            session.submit(url)
    finally:
        await session.close()


async def test_manual_callback_rejects_state_mismatch_without_exchange() -> None:
    flow = _Flow()
    session, _ = await _start(flow)
    try:
        with pytest.raises(ChatGPTError, match="does not match the current sign-in"):
            session.submit(_callback(code="authorization-code", state="wrong-state"))
    finally:
        await session.close()

    assert flow.codes == []


async def test_denied_sign_in_is_reported_without_exchange() -> None:
    flow = _Flow()
    session, authorization = await _start(flow)
    try:
        session.submit(_callback(error="access_denied", state=authorization["state"][0]))
        with pytest.raises(ChatGPTError, match="cancelled or denied"):
            await session.wait()
    finally:
        await session.close()

    assert flow.codes == []


async def test_failed_token_exchange_is_reported() -> None:
    session, authorization = await _start(_Flow(error=CredentialsRefreshError("rejected")))
    try:
        session.submit(_callback(code="authorization-code", state=authorization["state"][0]))
        with pytest.raises(ChatGPTError, match="token exchange"):
            await session.wait()
    finally:
        await session.close()


async def test_account_without_email_is_labeled_by_account_id() -> None:
    session, authorization = await _start(_Flow(access_token="opaque-token"))
    try:
        session.submit(_callback(code="authorization-code", state=authorization["state"][0]))
        account = await session.wait()
    finally:
        await session.close()

    assert account.email is None
    assert account.display_label == "account account-"
