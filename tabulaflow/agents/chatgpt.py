"""ChatGPT subscription authentication and OpenAI Responses transport."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, Protocol, cast
from uuid import uuid4

import httpx
import httpx2
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from tabulaflow.core._cache import (
    DEFAULT_CACHE_DIR,
    cache_lock,
    read_cached_model,
    stable_cache_key,
    write_cached_model,
)

CHATGPT_API_BASE_URL = "https://api.openai.com/v1"
CHATGPT_TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
CHATGPT_RESOURCE = CHATGPT_API_BASE_URL
CHATGPT_MODELS_URL = f"{CHATGPT_API_BASE_URL}/models"
CHATGPT_CLIENT_PLACEHOLDER = "chatgpt-subscription"
_TOKEN_REFRESH_LEEWAY_SECONDS = 60


class ChatGPTError(RuntimeError):
    """A ChatGPT authentication or model-discovery operation failed."""


class ChatGPTAuthenticationError(ChatGPTError):
    """ChatGPT credentials need user reauthorization."""


class ChatGPTCredential(BaseModel):
    """One registered ChatGPT account and its renewable OAuth credentials."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: uuid4().hex)
    issuer: str
    subject: str
    client_id: str
    ext_agent_host_id: str
    email: str | None = None
    id_token: str
    access_token: str
    refresh_token: str
    token_type: str = "Bearer"
    expires_at: int
    scopes: tuple[str, ...]
    saved_at: int

    @property
    def display_label(self) -> str:
        """Return a non-secret account label."""
        return self.email or f"account {self.subject[:8]}"


class ChatGPTCredentialRepository(Protocol):
    """Persistence operations required by token refresh."""

    def get(self, credential_id: str) -> ChatGPTCredential | None: ...

    def save(self, credential: ChatGPTCredential) -> ChatGPTCredential: ...

    def lock(self) -> AbstractContextManager[Any]: ...


@dataclass(frozen=True)
class ChatGPTModel:
    """A model visible to one ChatGPT account."""

    slug: str


class _ChatGPTModelCache(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    credential_id: str
    fetched_at: datetime
    models: tuple[str, ...]


class ChatGPTModelCatalog:
    """Account-keyed local model catalogs with freshness-based revalidation."""

    def __init__(
        self,
        directory: Path = DEFAULT_CACHE_DIR / "chatgpt-models",
        *,
        max_age: timedelta = timedelta(minutes=15),
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._directory = directory
        self._max_age = max_age
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._entries: dict[str, _ChatGPTModelCache] = {}

    async def cached(self, credential_id: str) -> tuple[ChatGPTModel, ...]:
        """Return the last successful catalog immediately, regardless of age."""
        entry = await self._read(credential_id)
        return self._models(entry)

    async def get(self, auth: ChatGPTAuth, *, force: bool = False) -> tuple[ChatGPTModel, ...]:
        """Return a fresh cache or fetch and cache the account's live catalog."""
        credential_id = auth.credential.id
        async with cache_lock(self._path(credential_id)):
            entry = await self._read(credential_id)
            if not force and entry is not None and self._clock() - entry.fetched_at < self._max_age:
                return self._models(entry)
            models = await auth.models()
            entry = _ChatGPTModelCache(
                credential_id=credential_id,
                fetched_at=self._clock(),
                models=tuple(model.slug for model in models),
            )
            self._entries[credential_id] = entry
            try:
                await write_cached_model(self._path(credential_id), entry)
            except OSError:
                pass
            return models

    async def _read(self, credential_id: str) -> _ChatGPTModelCache | None:
        if credential_id in self._entries:
            return self._entries[credential_id]
        try:
            entry = await read_cached_model(self._path(credential_id), _ChatGPTModelCache)
        except (OSError, ValidationError):
            return None
        if entry.schema_version != 1 or entry.credential_id != credential_id:
            return None
        self._entries[credential_id] = entry
        return entry

    def _path(self, credential_id: str) -> Path:
        return self._directory / f"{stable_cache_key(credential_id)}.json"

    @staticmethod
    def _models(entry: _ChatGPTModelCache | None) -> tuple[ChatGPTModel, ...]:
        return tuple(ChatGPTModel(slug) for slug in entry.models) if entry is not None else ()


class ChatGPTAuth:
    """Own one account's current credentials and serialized token refresh."""

    def __init__(
        self,
        credential: ChatGPTCredential,
        repository: ChatGPTCredentialRepository,
        *,
        client_factory: Callable[[], httpx.AsyncClient] = httpx.AsyncClient,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._credential = credential
        self._repository = repository
        self._client_factory = client_factory
        self._clock = clock
        self._refresh_lock = asyncio.Lock()

    @property
    def credential(self) -> ChatGPTCredential:
        """Return the latest credential snapshot."""
        return self._credential

    async def access_token(self) -> str:
        """Return a valid access token, refreshing it near expiry."""
        if self._credential.expires_at - _TOKEN_REFRESH_LEEWAY_SECONDS > self._clock():
            return self._credential.access_token
        async with self._refresh_lock:
            if self._credential.expires_at - _TOKEN_REFRESH_LEEWAY_SECONDS > self._clock():
                return self._credential.access_token
            async with _async_context(self._repository.lock()):
                latest = await asyncio.to_thread(self._repository.get, self._credential.id)
                if latest is None:
                    raise ChatGPTError("The saved ChatGPT account is unavailable. Sign in again.")
                self._credential = latest
                if latest.expires_at - _TOKEN_REFRESH_LEEWAY_SECONDS > self._clock():
                    return latest.access_token
                await self._refresh()
                return self._credential.access_token

    async def _refresh(self) -> None:
        credential = self._credential
        try:
            async with self._client_factory() as client:
                response = await client.post(
                    CHATGPT_TOKEN_URL,
                    data={
                        "grant_type": "refresh_token",
                        "client_id": credential.client_id,
                        "refresh_token": credential.refresh_token,
                        "resource": CHATGPT_RESOURCE,
                    },
                )
        except httpx.HTTPError as error:
            raise ChatGPTError("Could not refresh the ChatGPT session. Check your connection and retry.") from error
        if response.status_code in {400, 401, 403}:
            raise ChatGPTAuthenticationError("The ChatGPT session expired or was revoked. Reauthorize to continue.")
        if response.status_code != 200:
            raise ChatGPTError("Could not refresh the ChatGPT session. Retry.")
        payload = _json_object(response)
        access_token = _required_string(payload, "access_token")
        refresh_token = _optional_string(payload, "refresh_token") or credential.refresh_token
        expires_in = _expires_in(payload)
        scope = _optional_string(payload, "scope")
        saved_at = int(self._clock())
        updated = credential.model_copy(
            update={
                "access_token": access_token,
                "refresh_token": refresh_token,
                "expires_at": saved_at + expires_in,
                "scopes": tuple(scope.split()) if scope else credential.scopes,
                "saved_at": saved_at,
            }
        )
        await asyncio.to_thread(self._repository.save, updated)
        self._credential = updated

    async def models(self) -> tuple[ChatGPTModel, ...]:
        """List models visible to this ChatGPT account."""
        token = await self.access_token()
        try:
            async with self._client_factory() as client:
                response = await client.get(
                    CHATGPT_MODELS_URL,
                    headers={"Authorization": f"Bearer {token}"},
                )
        except httpx.HTTPError as error:
            raise ChatGPTError("Could not discover ChatGPT models. Check your connection and retry.") from error
        if response.status_code in {401, 403}:
            raise ChatGPTAuthenticationError("ChatGPT authorization expired. Reauthorize to continue.")
        if response.status_code != 200:
            raise ChatGPTError("Could not discover ChatGPT models. Reauthorize the account and retry.")
        payload = _json_object(response)
        values = payload.get("models")
        if not isinstance(values, list):
            raise ChatGPTError("ChatGPT returned an invalid model catalog.")
        models: list[ChatGPTModel] = []
        for value in values:
            if not isinstance(value, dict) or value.get("visibility") != "list":
                continue
            slug = value.get("slug")
            if not isinstance(slug, str) or not slug.strip():
                continue
            models.append(ChatGPTModel(slug=slug.strip()))
        if not models:
            raise ChatGPTError("No models are available for this ChatGPT account.")
        return tuple(models)


class _async_context:
    def __init__(self, context: AbstractContextManager[Any]) -> None:
        self._context = context

    async def __aenter__(self) -> Any:
        return await asyncio.to_thread(self._context.__enter__)

    async def __aexit__(self, *args: Any) -> None:
        await asyncio.to_thread(self._context.__exit__, *args)


class _ChatGPTBearerAuth(httpx2.Auth):
    def __init__(self, auth: ChatGPTAuth) -> None:
        self._auth = auth

    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        token = await self._auth.access_token()
        request.headers["Authorization"] = f"Bearer {token}"
        yield request


def build_chatgpt_model(model_name: str, auth: ChatGPTAuth) -> Any:
    """Build an OpenAI Responses model bound to one ChatGPT token provider."""
    from pydantic_ai.models.openai import OpenAIResponsesModel
    from pydantic_ai.profiles import ModelProfile
    from pydantic_ai.providers.openai import OpenAIProvider

    class ChatGPTOpenAIProvider(OpenAIProvider):
        @staticmethod
        def model_profile(model_name: str) -> ModelProfile | None:
            profile = OpenAIProvider.model_profile(model_name)
            if profile is None:
                return None
            return cast(
                ModelProfile,
                {
                    **profile,
                    "openai_responses_requires_streaming": True,
                    "openai_responses_requires_store_false": True,
                    "openai_responses_supports_websocket": False,
                    "openai_supports_batch_api": False,
                },
            )

    http_client = httpx2.AsyncClient(
        auth=_ChatGPTBearerAuth(auth),
        timeout=httpx2.Timeout(600, connect=5),
    )
    provider = ChatGPTOpenAIProvider(
        base_url=CHATGPT_API_BASE_URL,
        api_key=CHATGPT_CLIENT_PLACEHOLDER,
        http_client=http_client,
    )
    return OpenAIResponsesModel(cast(Any, model_name), provider=provider)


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
        raise ChatGPTError("ChatGPT returned incomplete credentials.")
    return value.strip()


def _optional_string(payload: dict[str, Any], name: str) -> str | None:
    value = payload.get(name)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _expires_in(payload: dict[str, Any]) -> int:
    value = payload.get("expires_in")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ChatGPTError("ChatGPT returned an invalid token expiry.")
    return value
