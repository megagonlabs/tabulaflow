"""Browser OAuth for ChatGPT subscription connections."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import time
import webbrowser
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, cast
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from tabulaflow.agents.chatgpt import CHATGPT_RESOURCE, CHATGPT_TOKEN_URL, ChatGPTCredential, ChatGPTError

CHATGPT_AUTHORIZATION_URL = "https://auth.openai.com/api/accounts/authorize"
CHATGPT_ISSUER = "https://auth.openai.com"
CHATGPT_JWKS_URL = "https://auth.openai.com/.well-known/jwks.json"
CHATGPT_SCOPES = (
    "openid",
    "profile",
    "email",
    "offline_access",
    "resource.invoke",
    "chatgpt.tokens.use.direct",
)
_DYNAMIC_CLIENT_ID = "dynamic_agent_client"
_CALLBACK_PATH = "/auth/callback"
_LOGIN_TIMEOUT_SECONDS = 600


class ChatGPTOAuth:
    """Run one cancellable loopback OAuth transaction."""

    def __init__(
        self,
        *,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
        opener: Callable[[str], Awaitable[None]] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._client_factory = client_factory or (lambda: httpx.AsyncClient(timeout=30))
        self._opener = opener or _open_browser
        self._clock = clock

    async def login(
        self,
        *,
        host_id: str,
        existing: ChatGPTCredential | None = None,
        on_authorization_url: Callable[[str], None] | None = None,
    ) -> ChatGPTCredential:
        """Authorize a new or existing account and return validated credentials."""
        session = await self.start(host_id=host_id, existing=existing, on_authorization_url=on_authorization_url)
        try:
            return await session.wait()
        finally:
            await session.close()

    async def start(
        self,
        *,
        host_id: str,
        existing: ChatGPTCredential | None = None,
        on_authorization_url: Callable[[str], None] | None = None,
    ) -> ChatGPTLoginSession:
        """Start a login session that accepts loopback or manually pasted callbacks."""
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        challenge = _base64url(hashlib.sha256(verifier.encode()).digest())
        callback_server = await _CallbackServer.start()
        redirect_uri = callback_server.redirect_uri
        parameters = {
            "client_id": existing.client_id if existing is not None else _DYNAMIC_CLIENT_ID,
            "ext_agent_host_id": host_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": " ".join(CHATGPT_SCOPES),
            "resource": CHATGPT_RESOURCE,
            "state": state,
            "nonce": nonce,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
        }
        if existing is None:
            parameters["agent_name_hint"] = "TabulaFlow"
        else:
            parameters["id_token_hint"] = existing.id_token
            if existing.email:
                parameters["login_hint"] = existing.email
        authorization_url = f"{CHATGPT_AUTHORIZATION_URL}?{urlencode(parameters)}"
        if on_authorization_url is not None:
            on_authorization_url(authorization_url)
        await self._opener(authorization_url)
        return ChatGPTLoginSession(self, callback_server, state, verifier, nonce, host_id, existing)

    async def _complete(
        self,
        callback: dict[str, str],
        *,
        state: str,
        redirect_uri: str,
        verifier: str,
        nonce: str,
        host_id: str,
        existing: ChatGPTCredential | None,
    ) -> ChatGPTCredential:
        if callback.get("state") != state:
            raise ChatGPTError("ChatGPT sign-in could not be verified. Retry.")
        if "error" in callback:
            raise ChatGPTError("ChatGPT sign-in was cancelled or denied.")
        code = callback.get("code")
        if not code:
            raise ChatGPTError("ChatGPT sign-in did not return an authorization code.")
        client_id = callback.get("client_id") or (existing.client_id if existing is not None else None)
        if not client_id or client_id == _DYNAMIC_CLIENT_ID:
            raise ChatGPTError("ChatGPT sign-in did not complete client registration.")
        if existing is not None and client_id != existing.client_id:
            raise ChatGPTError("ChatGPT returned a different client registration. Retry.")
        return await self._exchange(
            code=code,
            client_id=client_id,
            redirect_uri=redirect_uri,
            verifier=verifier,
            nonce=nonce,
            host_id=host_id,
            existing=existing,
        )

    async def _exchange(
        self,
        *,
        code: str,
        client_id: str,
        redirect_uri: str,
        verifier: str,
        nonce: str,
        host_id: str,
        existing: ChatGPTCredential | None,
    ) -> ChatGPTCredential:
        try:
            async with self._client_factory() as client:
                response = await client.post(
                    CHATGPT_TOKEN_URL,
                    data={
                        "grant_type": "authorization_code",
                        "client_id": client_id,
                        "code": code,
                        "redirect_uri": redirect_uri,
                        "code_verifier": verifier,
                        "resource": CHATGPT_RESOURCE,
                    },
                )
                if response.status_code != 200:
                    raise ChatGPTError("ChatGPT sign-in failed during token exchange. Retry.")
                payload = _json_object(response)
                id_token = _required_string(payload, "id_token")
                claims = await _verify_id_token(client, id_token, client_id=client_id, nonce=nonce, clock=self._clock)
                access_token = _required_string(payload, "access_token")
                refresh_token = _required_string(payload, "refresh_token")
                expires_in = _expires_in(payload)
                scopes = tuple(_required_string(payload, "scope").split())
        except httpx.HTTPError as error:
            raise ChatGPTError("Could not reach ChatGPT sign-in. Check your connection and retry.") from error
        required_scopes = {"offline_access", "resource.invoke", "chatgpt.tokens.use.direct"}
        if not required_scopes.issubset(scopes):
            raise ChatGPTError("ChatGPT subscription usage was not authorized. Enable it and retry.")
        subject = claims["sub"]
        assert isinstance(subject, str)
        if existing is not None and (existing.subject != subject or existing.issuer != CHATGPT_ISSUER):
            raise ChatGPTError("The authorized ChatGPT account did not match the selected account.")
        email = claims.get("email")
        saved_at = int(self._clock())
        return ChatGPTCredential(
            id=existing.id if existing is not None else secrets.token_hex(16),
            issuer=CHATGPT_ISSUER,
            subject=subject,
            client_id=client_id,
            ext_agent_host_id=host_id,
            email=email if isinstance(email, str) and email else None,
            id_token=id_token,
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=saved_at + expires_in,
            scopes=scopes,
            saved_at=saved_at,
        )


class ChatGPTLoginSession:
    """One active OAuth transaction with loopback and manual callback inputs."""

    def __init__(
        self,
        oauth: ChatGPTOAuth,
        server: _CallbackServer,
        state: str,
        verifier: str,
        nonce: str,
        host_id: str,
        existing: ChatGPTCredential | None,
    ) -> None:
        self._oauth = oauth
        self._server = server
        self._state = state
        self._verifier = verifier
        self._nonce = nonce
        self._host_id = host_id
        self._existing = existing

    @property
    def redirect_uri(self) -> str:
        """Return the loopback callback URI used for this transaction."""
        return self._server.redirect_uri

    async def wait(self) -> ChatGPTCredential:
        """Wait for the first callback and complete token validation."""
        try:
            callback = await asyncio.wait_for(self._server.callback(), timeout=_LOGIN_TIMEOUT_SECONDS)
        except TimeoutError as error:
            raise ChatGPTError("ChatGPT sign-in timed out. Retry.") from error
        return await self._oauth._complete(
            callback,
            state=self._state,
            redirect_uri=self._server.redirect_uri,
            verifier=self._verifier,
            nonce=self._nonce,
            host_id=self._host_id,
            existing=self._existing,
        )

    def submit(self, url: str) -> None:
        """Accept a full redirect URL copied from the browser."""
        try:
            parsed = urlsplit(url.strip())
        except ValueError as error:
            raise ChatGPTError("Paste the full redirect URL from your browser.") from error
        if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.path != _CALLBACK_PATH:
            raise ChatGPTError("Paste the full redirect URL from your browser.")
        parameters = {name: values[-1] for name, values in parse_qs(parsed.query).items() if values}
        if parameters.get("state") != self._state:
            raise ChatGPTError("This redirect URL does not match the current sign-in. Copy the full URL again.")
        if "error" not in parameters and not parameters.get("code"):
            raise ChatGPTError("The redirect URL is missing the authorization code. Copy the full URL again.")
        self._server.submit(parameters)

    async def close(self) -> None:
        """Stop the loopback listener and cancel any pending callback."""
        await self._server.close()


class _CallbackServer:
    def __init__(self, server: asyncio.AbstractServer, future: asyncio.Future[dict[str, str]]) -> None:
        self._server = server
        self._future = future
        sock = cast(Any, server).sockets[0]
        self.redirect_uri = f"http://127.0.0.1:{sock.getsockname()[1]}{_CALLBACK_PATH}"

    @classmethod
    async def start(cls) -> _CallbackServer:
        future: asyncio.Future[dict[str, str]] = asyncio.get_running_loop().create_future()
        holder: dict[str, _CallbackServer] = {}

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await holder["server"]._handle(reader, writer)

        try:
            server = await asyncio.start_server(handle, "127.0.0.1", 1455)
        except OSError:
            server = await asyncio.start_server(handle, "127.0.0.1", 0)
        callback_server = cls(server, future)
        holder["server"] = callback_server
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


async def _verify_id_token(
    client: httpx.AsyncClient,
    token: str,
    *,
    client_id: str,
    nonce: str,
    clock: Callable[[], float],
) -> dict[str, Any]:
    header, claims, signing_input, signature = _decode_jwt(token)
    if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
        raise ChatGPTError("ChatGPT returned an unsupported ID token.")
    kid = header["kid"]
    jwks = await _fetch_jwks(client)
    key = next((value for value in jwks if value.get("kid") == kid), None)
    if key is None:
        jwks = await _fetch_jwks(client)
        key = next((value for value in jwks if value.get("kid") == kid), None)
    if key is None:
        raise ChatGPTError("ChatGPT ID-token signing key was not found.")
    try:
        public_numbers = rsa.RSAPublicNumbers(
            e=_base64url_int(_required_jwk_string(key, "e")),
            n=_base64url_int(_required_jwk_string(key, "n")),
        )
        public_numbers.public_key().verify(
            signature,
            signing_input,
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except (InvalidSignature, ValueError, TypeError) as error:
        raise ChatGPTError("ChatGPT ID-token signature validation failed.") from error
    if claims.get("iss") != CHATGPT_ISSUER:
        raise ChatGPTError("ChatGPT ID-token issuer did not match.")
    audience = claims.get("aud")
    valid_audience = client_id in audience if isinstance(audience, list) else audience == client_id
    if not valid_audience:
        raise ChatGPTError("ChatGPT ID-token audience did not match.")
    expiration = claims.get("exp")
    issued_at = claims.get("iat")
    if (
        isinstance(expiration, bool)
        or not isinstance(expiration, (int, float))
        or expiration < clock() - 5
        or isinstance(issued_at, bool)
        or not isinstance(issued_at, (int, float))
    ):
        raise ChatGPTError("ChatGPT ID token is expired or incomplete.")
    if claims.get("nonce") != nonce:
        raise ChatGPTError("ChatGPT ID-token nonce did not match.")
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise ChatGPTError("ChatGPT ID token did not contain an account identity.")
    return claims


async def _fetch_jwks(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    response = await client.get(CHATGPT_JWKS_URL)
    if response.status_code != 200:
        raise ChatGPTError("Could not retrieve ChatGPT signing keys.")
    payload = _json_object(response)
    keys = payload.get("keys")
    if not isinstance(keys, list) or not all(isinstance(key, dict) for key in keys):
        raise ChatGPTError("ChatGPT returned invalid signing keys.")
    return keys


def _decode_jwt(token: str) -> tuple[dict[str, Any], dict[str, Any], bytes, bytes]:
    parts = token.split(".")
    if len(parts) != 3 or not all(parts):
        raise ChatGPTError("ChatGPT returned an invalid ID token.")
    try:
        header = json.loads(_base64url_decode(parts[0]))
        claims = json.loads(_base64url_decode(parts[1]))
        signature = _base64url_decode(parts[2])
    except (ValueError, UnicodeDecodeError) as error:
        raise ChatGPTError("ChatGPT returned an invalid ID token.") from error
    if not isinstance(header, dict) or not isinstance(claims, dict) or not signature:
        raise ChatGPTError("ChatGPT returned an invalid ID token.")
    return header, claims, f"{parts[0]}.{parts[1]}".encode(), signature


def _required_jwk_string(key: Mapping[str, Any], name: str) -> str:
    value = key.get(name)
    if not isinstance(value, str) or not value:
        raise ChatGPTError("ChatGPT returned an invalid signing key.")
    return value


def _base64url_int(value: str) -> int:
    return int.from_bytes(_base64url_decode(value), "big")


def _base64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as error:
        raise ChatGPTError("ChatGPT returned an invalid response.") from error
    if not isinstance(payload, dict):
        raise ChatGPTError("ChatGPT returned an invalid response.")
    return payload


def _required_string(payload: dict[str, Any], name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ChatGPTError("ChatGPT returned an incomplete sign-in response.")
    return value.strip()


def _expires_in(payload: dict[str, Any]) -> int:
    value = payload.get("expires_in")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ChatGPTError("ChatGPT returned an invalid token expiry.")
    return value
