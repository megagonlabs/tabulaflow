"""Cached models.dev catalog for the interactive model picker."""

from __future__ import annotations

import asyncio
import os
from calendar import monthrange
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import cache
from pathlib import Path

import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic_ai.providers import infer_provider_class
from pydantic_ai.providers.openai_codex import (
    CredentialsRefreshError,
    OpenAICodexCredentialSource,
    OpenAICodexProvider,
)

from tabulaflow import __version__
from tabulaflow.agents.runtime import ProviderCredentials, provider_credentials
from tabulaflow.app.credentials import ChatGPTAccountMissingError, ChatGPTAccountStore, SavedChatGPTAccount
from tabulaflow.app.providers import PROVIDER_SPECS
from tabulaflow.core._cache import DEFAULT_CACHE_DIR, cache_lock, read_cached_model, write_cached_model

MODEL_CATALOG_URL = "https://models.dev/api.json"
MODEL_CATALOG_CACHE_PATH = DEFAULT_CACHE_DIR / "model_catalog" / "models.dev.json"
MODEL_CATALOG_BUNDLED_PATH = Path(__file__).parent / "assets" / "model_catalog.json"
MODEL_CATALOG_MAX_AGE = timedelta(days=1)
MIN_MODEL_CONTEXT_TOKENS = 128_000
MODEL_RELEASE_MAX_AGE_MONTHS = 6
_CACHE_SCHEMA_VERSION = 5
VLLM_DISCOVERY_TIMEOUT_SECONDS = 5
DEFAULT_VLLM_BASE_URL = "http://127.0.0.1:8000/v1"
_INVALID_VLLM_API_ERROR = "no vLLM models API found — check that the URL ends in /v1"
CHATGPT_MODELS_CACHE_DIR = DEFAULT_CACHE_DIR / "model_catalog" / "chatgpt"
CHATGPT_DISCOVERY_TIMEOUT_SECONDS = 20
# The Codex model list hides models that need a newer Codex client than the one reported here.
CODEX_CLIENT_VERSION = "0.170.0"
_CHATGPT_SIGN_IN_AGAIN = "sign-in expired — sign in again"

_MODELS_DEV_PROVIDER_MAP: Mapping[str, str] = {
    catalog_id: provider.id for provider in PROVIDER_SPECS for catalog_id in provider.catalog_ids
}
_PYDANTIC_PROVIDER_PREFIXES = frozenset(_MODELS_DEV_PROVIDER_MAP.values())


class _CatalogEntry(BaseModel):
    id: str
    release_date: date


class _CatalogData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = _CACHE_SCHEMA_VERSION
    models: tuple[_CatalogEntry, ...]


class _BundledCatalog(_CatalogData):
    snapshot_date: date
    release_cutoff: date


class _CatalogCache(_CatalogData):
    checked_at: datetime
    etag: str | None = None


@dataclass(frozen=True)
class VLLMDiscoveryResult:
    """Models returned by a vLLM endpoint, or its discovery error."""

    models: tuple[str, ...] = ()
    error: str | None = None
    authentication_required: bool = False


class VLLMModelDiscovery:
    """Shared background model discovery for the active vLLM endpoint."""

    def __init__(self, *, base_url: str | None = None, api_key: str | None = None) -> None:
        selected = provider_credentials().get("vllm") or ProviderCredentials()
        if base_url is None:
            base_url = selected.base_url or os.getenv("VLLM_BASE_URL") or ""
        if api_key is None:
            api_key = selected.api_key or os.getenv("VLLM_API_KEY") or ""
        self.base_url = base_url.strip()
        self._api_key = api_key.strip()
        self.endpoint_label = _endpoint_label(self.base_url) if self.base_url else None
        self._task: asyncio.Task[VLLMDiscoveryResult] | None = None
        self._result: VLLMDiscoveryResult | None = None

    def configure(self, base_url: str, api_key: str, result: VLLMDiscoveryResult | None = None) -> None:
        """Switch discovery to a validated endpoint."""
        self.base_url = base_url
        self._api_key = api_key
        self.endpoint_label = _endpoint_label(base_url)
        self._task = None
        self._result = result

    def start(self) -> None:
        """Start discovery once when an endpoint is configured."""
        if self.base_url and self._task is None and self._result is None:
            self._task = asyncio.create_task(discover_vllm_models(self.base_url, self._api_key))

    async def warm(self) -> VLLMDiscoveryResult | None:
        """Wait for the shared discovery task, starting it when needed."""
        self.start()
        if self._result is not None:
            return self._result
        return await asyncio.shield(self._task) if self._task is not None else None

    def result(self) -> VLLMDiscoveryResult | None:
        """Return the completed result without waiting."""
        if self._result is not None:
            return self._result
        if self._task is None or not self._task.done():
            return None
        return self._task.result()


async def discover_vllm_models(base_url: str, api_key: str) -> VLLMDiscoveryResult:
    """Discover models exposed by one OpenAI-compatible vLLM endpoint."""
    headers = {"Accept": "application/json", "User-Agent": f"tabulaflow/{__version__}"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        async with httpx.AsyncClient(timeout=VLLM_DISCOVERY_TIMEOUT_SECONDS) as client:
            response = await client.get(f"{base_url.rstrip('/')}/models", headers=headers)
        if response.status_code in {401, 403}:
            return VLLMDiscoveryResult(error="authentication required", authentication_required=True)
        if response.status_code == 404:
            return VLLMDiscoveryResult(error=_INVALID_VLLM_API_ERROR)
        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError:
            return VLLMDiscoveryResult(error=_INVALID_VLLM_API_ERROR)
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list):
            return VLLMDiscoveryResult(error=_INVALID_VLLM_API_ERROR)
        model_ids = sorted(
            {
                item["id"].strip()
                for item in data
                if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip()
            }
        )
        if not model_ids:
            return VLLMDiscoveryResult(error="endpoint returned no models")
        return VLLMDiscoveryResult(tuple(f"vllm:{model_id}" for model_id in model_ids))
    except httpx.TimeoutException:
        return VLLMDiscoveryResult(error="connection timed out")
    except httpx.HTTPStatusError as error:
        return VLLMDiscoveryResult(error=f"endpoint returned HTTP {error.response.status_code}")
    except (httpx.InvalidURL, httpx.RequestError):
        return VLLMDiscoveryResult(error="could not connect to endpoint")


class _CodexModel(BaseModel):
    slug: str
    visibility: str | None = None


class _CodexModelList(BaseModel):
    models: tuple[_CodexModel, ...]


class _ChatGPTModelsCache(BaseModel):
    model_config = ConfigDict(extra="forbid")

    models: tuple[str, ...]


@dataclass(frozen=True)
class ChatGPTDiscoveryResult:
    """Models available to a ChatGPT subscription, or its discovery error."""

    models: tuple[str, ...] = ()
    error: str | None = None


class ChatGPTModelDiscovery:
    """Live model discovery for saved ChatGPT accounts that remembers each account's last list."""

    def __init__(self, store: ChatGPTAccountStore | None = None, *, cache_dir: Path = CHATGPT_MODELS_CACHE_DIR) -> None:
        self._store = store or ChatGPTAccountStore()
        self._cache_dir = cache_dir

    async def saved(self, account_id: str) -> tuple[str, ...] | None:
        """Return the account's last discovered models without accessing the network."""
        try:
            return (await read_cached_model(self._cache_path(account_id), _ChatGPTModelsCache)).models
        except (OSError, ValidationError):
            return None

    async def discover(self, account_id: str) -> ChatGPTDiscoveryResult:
        """Fetch the account's current models and remember them."""
        result = await discover_chatgpt_models(SavedChatGPTAccount(self._store, account_id))
        if result.error is None:
            await write_cached_model(self._cache_path(account_id), _ChatGPTModelsCache(models=result.models))
        return result

    def _cache_path(self, account_id: str) -> Path:
        return self._cache_dir / f"{account_id}.json"


async def discover_chatgpt_models(credentials: OpenAICodexCredentialSource) -> ChatGPTDiscoveryResult:
    """Discover the models a ChatGPT subscription can use through the Codex backend.

    Args:
        credentials: The subscription's credential source, which receives refreshed tokens.

    Returns:
        Visible models as ``openai:<model>`` IDs in the backend's order, or the discovery error.
    """
    try:
        async with OpenAICodexProvider(credential_source=credentials) as provider:
            client = provider.client.with_options(max_retries=0, timeout=CHATGPT_DISCOVERY_TIMEOUT_SECONDS)
            body = await client.get(
                "/models", cast_to=bytes, options={"params": {"client_version": CODEX_CLIENT_VERSION}}
            )
    except ChatGPTAccountMissingError:
        return ChatGPTDiscoveryResult(error="account is no longer saved — sign in again")
    except CredentialsRefreshError:
        return ChatGPTDiscoveryResult(error=_CHATGPT_SIGN_IN_AGAIN)
    except APITimeoutError:
        return ChatGPTDiscoveryResult(error="connection timed out")
    except APIConnectionError:
        return ChatGPTDiscoveryResult(error="could not connect to ChatGPT")
    except APIStatusError as error:
        if error.status_code == 401:
            return ChatGPTDiscoveryResult(error=_CHATGPT_SIGN_IN_AGAIN)
        return ChatGPTDiscoveryResult(error=f"ChatGPT returned HTTP {error.status_code}")
    try:
        listing = _CodexModelList.model_validate_json(body)
    except ValidationError:
        return ChatGPTDiscoveryResult(error="unexpected model list from ChatGPT")
    models = tuple(
        dict.fromkeys(f"openai:{model.slug}" for model in listing.models if model.slug and model.visibility != "hide")
    )
    return ChatGPTDiscoveryResult(models) if models else ChatGPTDiscoveryResult(error="no models available")


def _endpoint_label(base_url: str) -> str:
    try:
        url = httpx.URL(base_url)
    except httpx.InvalidURL:
        return "configured endpoint"
    host = url.host or "configured endpoint"
    authority = f"{host}:{url.port}" if url.port is not None else host
    path = url.path.rstrip("/")
    return f"{authority}{path}" if path else authority


class _ModelLimit(BaseModel):
    context: int | None = None


class _ModelModalities(BaseModel):
    output: tuple[str, ...] | None = None


class _CatalogModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    release_date: date
    tool_call: bool = False
    status: str | None = None
    limit: _ModelLimit = Field(default_factory=_ModelLimit)
    modalities: _ModelModalities = Field(default_factory=_ModelModalities)


@cache
def _installed_provider_prefixes() -> frozenset[str]:
    prefixes: set[str] = set()
    for prefix in set(_MODELS_DEV_PROVIDER_MAP.values()):
        try:
            infer_provider_class(prefix)
        except (ImportError, ValueError):
            continue
        prefixes.add(prefix)
    return frozenset(prefixes)


def _release_cutoff(snapshot_date: date) -> date:
    month_index = snapshot_date.year * 12 + snapshot_date.month - 1 - MODEL_RELEASE_MAX_AGE_MONTHS
    year, zero_based_month = divmod(month_index, 12)
    month = zero_based_month + 1
    return date(year, month, min(snapshot_date.day, monthrange(year, month)[1]))


def _parse_catalog(
    payload: object,
    *,
    release_cutoff: date,
    provider_prefixes: frozenset[str] | None = None,
) -> tuple[_CatalogEntry, ...]:
    if not isinstance(payload, dict):
        raise ValueError("models.dev returned a non-object catalog")

    supported = provider_prefixes if provider_prefixes is not None else _PYDANTIC_PROVIDER_PREFIXES
    models: dict[str, _CatalogEntry] = {}
    for catalog_provider, provider_prefix in _MODELS_DEV_PROVIDER_MAP.items():
        if provider_prefix not in supported or catalog_provider not in payload:
            continue
        provider = payload[catalog_provider]
        if not isinstance(provider, dict) or not isinstance(provider.get("models"), dict):
            continue
        for raw_model in provider["models"].values():
            try:
                model = _CatalogModel.model_validate(raw_model)
            except ValidationError:
                continue
            outputs = model.modalities.output
            if (
                model.tool_call
                and model.status not in {"deprecated", "alpha"}
                and model.limit.context is not None
                and model.limit.context >= MIN_MODEL_CONTEXT_TOKENS
                and outputs is not None
                and set(outputs) == {"text"}
                and model.release_date >= release_cutoff
            ):
                model_id = f"{provider_prefix}:{model.id}"
                existing = models.get(model_id)
                if existing is None or model.release_date > existing.release_date:
                    models[model_id] = _CatalogEntry(id=model_id, release_date=model.release_date)
    return tuple(sorted(models.values(), key=lambda model: model.id))


def _available_models(
    models: tuple[_CatalogEntry, ...],
    *,
    release_cutoff: date,
    provider_prefixes: frozenset[str] | None = None,
) -> tuple[str, ...]:
    installed = provider_prefixes if provider_prefixes is not None else _installed_provider_prefixes()
    return tuple(
        model.id
        for model in models
        if model.id.partition(":")[0] in installed and model.release_date >= release_cutoff
    )


async def _available_models_async(
    models: tuple[_CatalogEntry, ...],
    *,
    release_cutoff: date,
) -> tuple[str, ...]:
    return await asyncio.to_thread(_available_models, models, release_cutoff=release_cutoff)


def llm_model_catalog(
    *,
    current: str,
    recommended: tuple[str, ...],
    provider: str | None = None,
    pinned: tuple[str, ...] = (),
    available: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Order models from the selected provider, with the current model first."""
    provider = provider or current.partition(":")[0]
    selected = (current,) if current.partition(":")[0] == provider else ()
    candidates = (*selected, *recommended, *pinned, *available)
    return tuple(dict.fromkeys(model for model in candidates if model.partition(":")[0] == provider))


async def _read_cache(path: Path) -> _CatalogCache | None:
    try:
        cache_entry = await read_cached_model(path, _CatalogCache)
    except (OSError, ValidationError):
        return None
    return cache_entry if cache_entry.schema_version == _CACHE_SCHEMA_VERSION else None


async def _read_bundled_catalog(path: Path) -> _BundledCatalog | None:
    try:
        catalog = await read_cached_model(path, _BundledCatalog)
    except (OSError, ValidationError):
        return None
    return catalog if catalog.schema_version == _CACHE_SCHEMA_VERSION else None


async def load_local_model_catalog(
    *,
    path: Path = MODEL_CATALOG_CACHE_PATH,
    bundled_path: Path = MODEL_CATALOG_BUNDLED_PATH,
) -> tuple[str, ...]:
    """Return the user cache or bundled catalog without accessing the network."""
    bundled = await _read_bundled_catalog(bundled_path)
    if bundled is None:
        return ()
    catalog: _CatalogData = await _read_cache(path) or bundled
    return await _available_models_async(catalog.models, release_cutoff=bundled.release_cutoff)


async def load_model_catalog(
    *,
    path: Path = MODEL_CATALOG_CACHE_PATH,
    bundled_path: Path = MODEL_CATALOG_BUNDLED_PATH,
    now: datetime | None = None,
    client: httpx.AsyncClient | None = None,
) -> tuple[str, ...]:
    """Conditionally refresh the catalog, retaining local data on failure."""
    checked_at = now or datetime.now(timezone.utc)
    async with cache_lock(path):
        bundled = await _read_bundled_catalog(bundled_path)
        if bundled is None:
            return ()
        cached = await _read_cache(path)
        local: _CatalogData = cached or bundled
        if cached is not None and checked_at - cached.checked_at.astimezone(timezone.utc) < MODEL_CATALOG_MAX_AGE:
            return await _available_models_async(
                cached.models,
                release_cutoff=bundled.release_cutoff,
            )

        headers = {"Accept": "application/json", "User-Agent": f"tabulaflow/{__version__}"}
        if cached is not None and cached.etag is not None:
            headers["If-None-Match"] = cached.etag

        owns_client = client is None
        http_client = client or httpx.AsyncClient(follow_redirects=True, timeout=10)
        try:
            response = await http_client.get(MODEL_CATALOG_URL, headers=headers)
            if response.status_code == 304 and cached is not None:
                refreshed = cached.model_copy(update={"checked_at": checked_at})
            else:
                response.raise_for_status()
                models = await asyncio.to_thread(
                    lambda: _parse_catalog(
                        response.json(),
                        release_cutoff=bundled.release_cutoff,
                    )
                )
                refreshed = _CatalogCache(
                    checked_at=checked_at,
                    etag=response.headers.get("etag"),
                    models=models,
                )
            await write_cached_model(path, refreshed)
            return await _available_models_async(
                refreshed.models,
                release_cutoff=bundled.release_cutoff,
            )
        except (httpx.HTTPError, ValueError, ValidationError):
            return await _available_models_async(
                local.models,
                release_cutoff=bundled.release_cutoff,
            )
        finally:
            if owns_client:
                await http_client.aclose()


class ModelCatalog:
    """Process-local model catalog with local-first background refresh."""

    def __init__(
        self,
        *,
        path: Path = MODEL_CATALOG_CACHE_PATH,
        bundled_path: Path = MODEL_CATALOG_BUNDLED_PATH,
    ) -> None:
        self._path = path
        self._bundled_path = bundled_path
        self._models: tuple[str, ...] | None = None
        self._load_lock = asyncio.Lock()
        self._warm_lock = asyncio.Lock()
        self._refresh_attempted = False

    async def get(self) -> tuple[str, ...]:
        """Return local models without waiting for a network refresh."""
        async with self._load_lock:
            if self._models is None:
                self._models = await load_local_model_catalog(
                    path=self._path,
                    bundled_path=self._bundled_path,
                )
            return self._models

    async def warm(self) -> tuple[str, ...]:
        """Load local models, then refresh them at most once for this process."""
        await self.get()
        async with self._warm_lock:
            if not self._refresh_attempted:
                self._refresh_attempted = True
                self._models = await load_model_catalog(
                    path=self._path,
                    bundled_path=self._bundled_path,
                )
            assert self._models is not None
            return self._models
