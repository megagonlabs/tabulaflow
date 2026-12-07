"""Browser sign-in for ChatGPT subscription connections."""

from __future__ import annotations

import asyncio
import base64
import json
import webbrowser
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
from pydantic_ai.providers.openai_codex import CredentialsRefreshError, OpenAICodexOAuthFlow

from tabulaflow.app.credentials import ChatGPTAccount

_CALLBACK_PATH = "/auth/callback"
_CALLBACK_PORT = 1455
_LOGIN_TIMEOUT_SECONDS = 600
_PROFILE_CLAIM = "https://api.openai.com/profile"


class ChatGPTError(RuntimeError):
    """A ChatGPT sign-in failed."""


class ChatGPTOAuth:
    """Start cancellable browser sign-ins to a ChatGPT subscription."""

    def __init__(
        self,
        *,
        flow_factory: Callable[[], OpenAICodexOAuthFlow] = OpenAICodexOAuthFlow,
        opener: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._flow_factory = flow_factory
        self._opener = opener or _open_browser

    async def start(self, *, on_authorization_url: Callable[[str], None] | None = None) -> ChatGPTLoginSession:
        """Open the browser sign-in and accept its loopback or manually pasted callback."""
        flow = self._flow_factory()
        callback_server = await _CallbackServer.start()
        authorization_url = flow.authorization_url()
        if on_authorization_url is not None:
            on_authorization_url(authorization_url)
        await self._opener(authorization_url)
        return ChatGPTLoginSession(flow, callback_server)


class ChatGPTLoginSession:
    """One active sign-in with loopback and manual callback inputs."""

    def __init__(self, flow: OpenAICodexOAuthFlow, server: _CallbackServer) -> None:
        self._flow = flow
        self._server = server

    async def wait(self) -> ChatGPTAccount:
        """Wait for the first callback and exchange its authorization code."""
        try:
            callback = await asyncio.wait_for(self._server.callback(), timeout=_LOGIN_TIMEOUT_SECONDS)
        except TimeoutError as error:
            raise ChatGPTError("ChatGPT sign-in timed out. Retry.") from error
        if callback.get("state") != self._flow.state:
            raise ChatGPTError("ChatGPT sign-in could not be verified. Retry.")
        if "error" in callback:
            raise ChatGPTError("ChatGPT sign-in was cancelled or denied.")
        code = callback.get("code")
        if not code:
            raise ChatGPTError("ChatGPT sign-in did not return an authorization code.")
        try:
            credentials = await self._flow.exchange_code(code)
        except CredentialsRefreshError as error:
            raise ChatGPTError("ChatGPT sign-in failed during token exchange. Retry.") from error
        except httpx2.HTTPError as error:
            raise ChatGPTError("Could not reach ChatGPT sign-in. Check your connection and retry.") from error
        return ChatGPTAccount(
            account_id=credentials.account_id,
            email=_email(credentials.access_token),
            access_token=credentials.access_token,
            refresh_token=credentials.refresh_token,
        )

    def submit(self, url: str) -> None:
        """Accept a full redirect URL copied from the browser."""
        try:
            parsed = urlsplit(url.strip())
            port = parsed.port
        except ValueError as error:
            raise ChatGPTError("Paste the full redirect URL from your browser.") from error
        if (
            parsed.scheme != "http"
            or parsed.hostname not in {"localhost", "127.0.0.1"}
            or port != _CALLBACK_PORT
            or parsed.path != _CALLBACK_PATH
        ):
            raise ChatGPTError("Paste the full redirect URL from your browser.")
        parameters = {name: values[-1] for name, values in parse_qs(parsed.query).items() if values}
        if parameters.get("state") != self._flow.state:
            raise ChatGPTError("This redirect URL does not match the current sign-in. Copy the full URL again.")
        if "error" not in parameters and not parameters.get("code"):
            raise ChatGPTError("The redirect URL is missing the authorization code. Copy the full URL again.")
        self._server.submit(parameters)

    async def close(self) -> None:
        """Stop the loopback listener and cancel any pending callback."""
        await self._server.close()


class _CallbackServer:
    """Receive the callback on the redirect port, or only manual input when the port is taken."""

    def __init__(self, future: asyncio.Future[dict[str, str]]) -> None:
        self._future = future
        self._server: asyncio.AbstractServer | None = None

    @classmethod
    async def start(cls) -> _CallbackServer:
        callback_server = cls(asyncio.get_running_loop().create_future())
        try:
            callback_server._server = await asyncio.start_server(callback_server._handle, "localhost", _CALLBACK_PORT)
        except OSError:
            pass
        return callback_server

    async def callback(self) -> dict[str, str]:
        return await asyncio.shield(self._future)

    def submit(self, parameters: dict[str, str]) -> None:
        """Complete the transaction once, from HTTP or manual input."""
        if not self._future.done():
            self._future.set_result(parameters)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=10)
            parts = request_line.decode("ascii", errors="replace").strip().split(" ")
            while await reader.readline() not in {b"\r\n", b"\n", b""}:
                pass
            if len(parts) != 3 or parts[0] != "GET":
                await _write_response(writer, 400, "Invalid authorization callback.")
                return
            url = urlsplit(parts[1])
            if url.path != _CALLBACK_PATH:
                await _write_response(writer, 404, "Not found.")
                return
            parameters = {name: values[-1] for name, values in parse_qs(url.query).items() if values}
            self.submit(parameters)
            await _write_response(writer, 200, "Authorization received. Return to TabulaFlow.")
        except (asyncio.IncompleteReadError, ConnectionError, TimeoutError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        if not self._future.done():
            self._future.cancel()


async def _write_response(writer: asyncio.StreamWriter, status: int, message: str) -> None:
    reason = "OK" if status == 200 else "Error"
    body = f"<!doctype html><meta charset=utf-8><title>TabulaFlow</title><p>{message}</p>".encode()
    writer.write(
        f"HTTP/1.1 {status} {reason}\r\nContent-Type: text/html; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
        + body
    )
    await writer.drain()


async def _open_browser(url: str) -> None:
    await asyncio.to_thread(webbrowser.open, url)


def _email(access_token: str) -> str | None:
    """Read the account email from the access token for display only; the signature is not verified."""
    try:
        payload = access_token.split(".")[1]
        claims: Any = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        email = claims[_PROFILE_CLAIM]["email"]
    except (IndexError, ValueError, KeyError, TypeError):
        return None
    return email if isinstance(email, str) and email else None
