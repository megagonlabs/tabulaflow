from __future__ import annotations

import base64
import hashlib
import json
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from tabulaflow.agents.chatgpt import CHATGPT_TOKEN_URL, ChatGPTCredential, ChatGPTError
from tabulaflow.app.chatgpt_oauth import CHATGPT_JWKS_URL, CHATGPT_SCOPES, ChatGPTOAuth

_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_KID = "test-key"


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def _b64_int(value: int) -> str:
    return _b64(value.to_bytes((value.bit_length() + 7) // 8, "big"))


def _jwt(claims: dict[str, Any], *, wrong_key: bool = False) -> str:
    header = _b64(json.dumps({"alg": "RS256", "kid": _KID, "typ": "JWT"}).encode())
    payload = _b64(json.dumps(claims).encode())
    signing_input = f"{header}.{payload}".encode()
    key = _OTHER_KEY if wrong_key else _PRIVATE_KEY
    signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{payload}.{_b64(signature)}"


def _existing() -> ChatGPTCredential:
    return ChatGPTCredential(
        id="saved-registration",
        issuer="https://auth.openai.com",
        subject="subject-1",
        client_id="oaiapp_saved",
        ext_agent_host_id="urn:uuid:host-1",
        email="user@example.com",
        id_token="retained-id-token",
        access_token="old-access",
        refresh_token="old-refresh",
        expires_at=2000,
        scopes=CHATGPT_SCOPES,
        saved_at=900,
    )


@pytest.mark.parametrize("reauthorize", [False, True], ids=["new-registration", "returning-account"])
async def test_oauth_login_uses_loopback_pkce_and_validates_signed_id_token(reauthorize: bool) -> None:
    existing = _existing() if reauthorize else None
    client_id = existing.client_id if existing is not None else "oaiapp_issued"
    authorization: dict[str, list[str]] = {}
    exchanges: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url == CHATGPT_JWKS_URL:
            numbers = _PRIVATE_KEY.public_key().public_numbers()
            return httpx.Response(
                200,
                json={"keys": [{"kty": "RSA", "kid": _KID, "n": _b64_int(numbers.n), "e": _b64_int(numbers.e)}]},
            )
        assert request.url == CHATGPT_TOKEN_URL
        form = parse_qs(request.content.decode())
        exchanges.append(form)
        nonce = authorization["nonce"][0]
        id_token = _jwt(
            {
                "iss": "https://auth.openai.com",
                "sub": "subject-1",
                "aud": client_id,
                "nonce": nonce,
                "iat": 900,
                "exp": 5000,
                "email": "user@example.com",
            }
        )
        return httpx.Response(
            200,
            json={
                "id_token": id_token,
                "access_token": "access-token",
                "refresh_token": "refresh-token",
                "expires_in": 3600,
                "scope": " ".join(CHATGPT_SCOPES),
            },
        )

    async def opener(url: str) -> None:
        authorization.update(parse_qs(urlsplit(url).query))
        redirect_uri = authorization["redirect_uri"][0]
        callback = {
            "code": "authorization-code",
            "state": authorization["state"][0],
        }
        if not reauthorize:
            callback["client_id"] = client_id
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.get(f"{redirect_uri}?{urlencode(callback)}")
        assert response.status_code == 200

    oauth = ChatGPTOAuth(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        opener=opener,
        clock=lambda: 1000,
    )

    credential = await oauth.login(host_id="urn:uuid:host-1", existing=existing)

    assert credential.id == (existing.id if existing is not None else credential.id)
    assert credential.subject == "subject-1"
    assert credential.client_id == client_id
    assert credential.ext_agent_host_id == "urn:uuid:host-1"
    assert credential.access_token == "access-token"
    assert credential.refresh_token == "refresh-token"
    assert credential.expires_at == 4600
    assert credential.scopes == CHATGPT_SCOPES
    assert authorization["client_id"] == [client_id if reauthorize else "dynamic_agent_client"]
    assert authorization["code_challenge_method"] == ["S256"]
    verifier = exchanges[0]["code_verifier"][0]
    assert authorization["code_challenge"] == [_b64(hashlib.sha256(verifier.encode()).digest())]
    assert exchanges[0]["redirect_uri"] == authorization["redirect_uri"]
    assert exchanges[0]["resource"] == ["https://api.openai.com/v1"]
    if reauthorize:
        assert "agent_name_hint" not in authorization
        assert authorization["id_token_hint"] == ["retained-id-token"]
        assert authorization["login_hint"] == ["user@example.com"]
    else:
        assert authorization["agent_name_hint"] == ["TabulaFlow"]
        assert "id_token_hint" not in authorization


async def test_oauth_rejects_invalid_id_token_signature() -> None:
    authorization: dict[str, list[str]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url == CHATGPT_JWKS_URL:
            numbers = _PRIVATE_KEY.public_key().public_numbers()
            return httpx.Response(
                200,
                json={"keys": [{"kty": "RSA", "kid": _KID, "n": _b64_int(numbers.n), "e": _b64_int(numbers.e)}]},
            )
        return httpx.Response(
            200,
            json={
                "id_token": _jwt(
                    {
                        "iss": "https://auth.openai.com",
                        "sub": "subject-1",
                        "aud": "oaiapp_issued",
                        "nonce": authorization["nonce"][0],
                        "iat": 900,
                        "exp": 5000,
                    },
                    wrong_key=True,
                ),
                "access_token": "access-token",
                "refresh_token": "refresh-token",
                "expires_in": 3600,
                "scope": " ".join(CHATGPT_SCOPES),
            },
        )

    async def opener(url: str) -> None:
        authorization.update(parse_qs(urlsplit(url).query))
        callback = urlencode(
            {
                "code": "authorization-code",
                "state": authorization["state"][0],
                "client_id": "oaiapp_issued",
            }
        )
        async with httpx.AsyncClient(trust_env=False) as client:
            await client.get(f"{authorization['redirect_uri'][0]}?{callback}")

    oauth = ChatGPTOAuth(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        opener=opener,
        clock=lambda: 1000,
    )

    with pytest.raises(ChatGPTError, match="signature validation failed"):
        await oauth.login(host_id="urn:uuid:host-1")


async def test_oauth_rejects_state_mismatch_before_token_exchange() -> None:
    exchanged = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal exchanged
        exchanged = True
        return httpx.Response(500)

    async def opener(url: str) -> None:
        parameters = parse_qs(urlsplit(url).query)
        callback = urlencode({"code": "authorization-code", "state": "wrong-state"})
        async with httpx.AsyncClient(trust_env=False) as client:
            await client.get(f"{parameters['redirect_uri'][0]}?{callback}")

    oauth = ChatGPTOAuth(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        opener=opener,
        clock=lambda: 1000,
    )

    with pytest.raises(ChatGPTError, match="could not be verified"):
        await oauth.login(host_id="urn:uuid:host-1")
    assert not exchanged


async def test_oauth_manual_callback_completes_pkce_exchange() -> None:
    authorization: dict[str, list[str]] = {}
    exchanges: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url == CHATGPT_JWKS_URL:
            numbers = _PRIVATE_KEY.public_key().public_numbers()
            return httpx.Response(
                200,
                json={"keys": [{"kty": "RSA", "kid": _KID, "n": _b64_int(numbers.n), "e": _b64_int(numbers.e)}]},
            )
        form = parse_qs(request.content.decode())
        exchanges.append(form)
        id_token = _jwt(
            {
                "iss": "https://auth.openai.com",
                "sub": "subject-1",
                "aud": "oaiapp_issued",
                "nonce": authorization["nonce"][0],
                "iat": 900,
                "exp": 5000,
                "email": "user@example.com",
            }
        )
        return httpx.Response(
            200,
            json={
                "id_token": id_token,
                "access_token": "access-token",
                "refresh_token": "refresh-token",
                "expires_in": 3600,
                "scope": " ".join(CHATGPT_SCOPES),
            },
        )

    async def opener(url: str) -> None:
        authorization.update(parse_qs(urlsplit(url).query))

    oauth = ChatGPTOAuth(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        opener=opener,
        clock=lambda: 1000,
    )
    session = await oauth.start(host_id="urn:uuid:host-1")
    callback = urlencode(
        {
            "code": "authorization-code",
            "state": authorization["state"][0],
            "client_id": "oaiapp_issued",
        }
    )

    session.submit(f"{session.redirect_uri}?{callback}")
    credential = await session.wait()
    await session.close()

    assert credential.client_id == "oaiapp_issued"
    assert credential.access_token == "access-token"
    assert len(exchanges) == 1
    verifier = exchanges[0]["code_verifier"][0]
    assert authorization["code_challenge"] == [_b64(hashlib.sha256(verifier.encode()).digest())]


async def test_oauth_manual_callback_rejects_state_mismatch_without_exchange() -> None:
    exchanged = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal exchanged
        exchanged = True
        return httpx.Response(500)

    async def opener(url: str) -> None:
        pass

    oauth = ChatGPTOAuth(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        opener=opener,
        clock=lambda: 1000,
    )
    session = await oauth.start(host_id="urn:uuid:host-1")

    with pytest.raises(ChatGPTError, match="does not match the current sign-in"):
        session.submit(f"{session.redirect_uri}?code=authorization-code&state=wrong-state")
    await session.close()

    assert not exchanged
