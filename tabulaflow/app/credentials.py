"""Owner-only local credential persistence for the interactive application."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from pydantic_ai.providers.openai_codex import OpenAICodexCredentials, OpenAICodexCredentialSource

from tabulaflow._paths import DEFAULT_HOME_DIR
from tabulaflow.agents.runtime import ProviderCredentials, set_openai_codex_credentials, set_provider_credentials
from tabulaflow.app.config import (
    APIKeyPreference,
    ChatGPTPreference,
    ClaudeCodePreference,
    ConnectionPreference,
    EndpointConnection,
)
from tabulaflow.app.providers import PROVIDER_SPECS, ProviderSpec

CREDENTIALS_PATH = DEFAULT_HOME_DIR / "credentials.json"


def mask_api_key(key: str | None) -> str | None:
    """Return a masked API key suitable for display."""
    if key is None or len(key) < 12:
        return None
    return f"{key[:3]}***{key[-4:]}"


class InvalidCredentialStoreError(ValueError):
    """The credential store could not be parsed or validated."""


class ChatGPTAccountMissingError(RuntimeError):
    """The selected ChatGPT account is no longer saved."""


class ChatGPTAccount(BaseModel):
    """One signed-in ChatGPT account and its rotating credentials."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: uuid4().hex)
    account_id: str = Field(min_length=1)
    email: str | None = None
    access_token: str = Field(min_length=1, repr=False)
    refresh_token: str = Field(min_length=1, repr=False)

    @property
    def display_label(self) -> str:
        """Return a non-secret account label."""
        return self.email or f"account {self.account_id[:8]}"

    @property
    def credentials(self) -> OpenAICodexCredentials:
        """Return the credentials in Pydantic AI's Codex form."""
        return OpenAICodexCredentials(
            access_token=self.access_token,
            refresh_token=self.refresh_token,
            account_id=self.account_id,
        )


class _CredentialDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2] = 2
    api_keys: dict[str, str] = Field(default_factory=dict)
    chatgpt_accounts: dict[str, ChatGPTAccount] = Field(default_factory=dict)

    @field_validator("api_keys")
    @classmethod
    def valid_api_keys(cls, values: dict[str, str]) -> dict[str, str]:
        """Reject empty names and keys."""
        if not all(name and key.strip() for name, key in values.items()):
            raise ValueError("API keys must have non-empty names and values")
        return values


class _CredentialFile:
    def __init__(self, path: Path) -> None:
        self.path = path

    def lock(self) -> FileLock:
        return FileLock(f"{self.path}.lock")

    def load(self) -> _CredentialDocument:
        try:
            with self.path.open() as file:
                values = json.load(file)
        except FileNotFoundError:
            return _CredentialDocument()
        except (OSError, json.JSONDecodeError) as error:
            raise InvalidCredentialStoreError(self.invalid_message()) from error
        try:
            return _CredentialDocument.model_validate(values)
        except ValidationError as error:
            raise InvalidCredentialStoreError(self.invalid_message()) from error

    def save(self, document: _CredentialDocument) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=self.path.parent)
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w") as file:
                json.dump(document.model_dump(mode="json"), file, indent=2)
                file.write("\n")
            os.replace(temporary_path, self.path)
        finally:
            temporary_path.unlink(missing_ok=True)

    def invalid_message(self) -> str:
        path = str(self.path).replace(str(Path.home()), "~", 1)
        return f"Invalid credential store: {path}. Fix or delete the file."


class APIKeyStore:
    """Persist API keys by the environment variable consumed by their provider."""

    def __init__(self, path: Path = CREDENTIALS_PATH) -> None:
        self.path = path
        self._file = _CredentialFile(path)

    def load(self) -> dict[str, str]:
        """Load saved keys without modifying process credentials."""
        return dict(self._file.load().api_keys)

    def get(self, name: str) -> str | None:
        """Return one saved key, if present."""
        return self._file.load().api_keys.get(name)

    def save(self, name: str, key: str) -> None:
        """Atomically save a key in an owner-only file."""
        with self._file.lock():
            document = self._file.load()
            document.api_keys[name] = key
            self._file.save(document)

    def delete(self, name: str) -> None:
        """Remove a saved key if present."""
        with self._file.lock():
            document = self._file.load()
            if name in document.api_keys:
                del document.api_keys[name]
                self._file.save(document)


def _chatgpt_identity(account: ChatGPTAccount) -> str:
    return account.email.strip().casefold() if account.email and account.email.strip() else account.account_id


class ChatGPTAccountStore:
    """Persist one ChatGPT connection per normalized email or account."""

    def __init__(self, path: Path = CREDENTIALS_PATH) -> None:
        self.path = path
        self._file = _CredentialFile(path)

    def list(self) -> tuple[ChatGPTAccount, ...]:
        """Return saved accounts in stable display order."""
        accounts = self._file.load().chatgpt_accounts.values()
        return tuple(sorted(accounts, key=lambda account: (account.display_label.casefold(), account.id)))

    def get(self, account_id: str) -> ChatGPTAccount | None:
        """Return one saved account."""
        return self._file.load().chatgpt_accounts.get(account_id)

    def save(self, account: ChatGPTAccount) -> ChatGPTAccount:
        """Save a signed-in account, replacing an earlier sign-in to the same account."""
        with self._file.lock():
            document = self._file.load()
            existing = next(
                (
                    saved
                    for saved in document.chatgpt_accounts.values()
                    if _chatgpt_identity(saved) == _chatgpt_identity(account)
                ),
                None,
            )
            if existing is not None:
                del document.chatgpt_accounts[existing.id]
                account = account.model_copy(update={"id": existing.id})
            document.chatgpt_accounts[account.id] = account
            self._file.save(document)
            return account

    def update_credentials(self, account_id: str, credentials: OpenAICodexCredentials) -> None:
        """Replace one account's rotated tokens."""
        with self._file.lock():
            document = self._file.load()
            account = document.chatgpt_accounts.get(account_id)
            if account is None:
                raise ChatGPTAccountMissingError(_MISSING_ACCOUNT_MESSAGE)
            document.chatgpt_accounts[account_id] = account.model_copy(
                update={"access_token": credentials.access_token, "refresh_token": credentials.refresh_token}
            )
            self._file.save(document)

    def delete(self, account_id: str) -> None:
        """Remove one saved account."""
        with self._file.lock():
            document = self._file.load()
            if account_id in document.chatgpt_accounts:
                del document.chatgpt_accounts[account_id]
                self._file.save(document)


_MISSING_ACCOUNT_MESSAGE = "The selected ChatGPT account is no longer saved. Sign in again in /config."


class SavedChatGPTAccount(OpenAICodexCredentialSource):
    """Serve one saved ChatGPT account to ``openai-codex:`` models and persist its refreshed tokens."""

    def __init__(self, store: ChatGPTAccountStore, account_id: str) -> None:
        self._store = store
        self._account_id = account_id

    async def load(self) -> OpenAICodexCredentials:
        """Return the account's stored credentials."""
        account = await asyncio.to_thread(self._store.get, self._account_id)
        if account is None:
            raise ChatGPTAccountMissingError(_MISSING_ACCOUNT_MESSAGE)
        return account.credentials

    async def save(self, credentials: OpenAICodexCredentials) -> None:
        """Persist a refreshed credential set."""
        await asyncio.to_thread(self._store.update_credentials, self._account_id, credentials)


# vLLM's own placeholder for a server without authentication. Passing it keeps
# the provider from falling back to VLLM_API_KEY, which may belong to another server.
_UNAUTHENTICATED_VLLM_KEY = "api-key-not-set"


@dataclass(frozen=True)
class SelectedAPIKey:
    """The API key a provider connection uses and where it comes from."""

    variable: str
    key: str
    source: Literal["environment", "saved"]


def selected_api_key(
    provider: ProviderSpec,
    preference: ConnectionPreference | None,
    saved: Mapping[str, str],
) -> SelectedAPIKey | None:
    """Return the API key a provider connection uses, or None without one.

    A selected saved key applies first; otherwise the environment applies, then,
    unless the environment was selected, any saved key.
    """
    if isinstance(preference, ClaudeCodePreference):
        return None
    if isinstance(preference, APIKeyPreference) and preference.source == "saved":
        key = saved.get(preference.variable)
        return SelectedAPIKey(preference.variable, key, "saved") if key else None
    for name in provider.api_key_vars:
        if key := os.getenv(name, "").strip():
            return SelectedAPIKey(name, key, "environment")
    if isinstance(preference, APIKeyPreference):
        return None
    return next((SelectedAPIKey(name, saved[name], "saved") for name in provider.api_key_vars if saved.get(name)), None)


def _saved_api_key(
    provider: ProviderSpec,
    preference: ConnectionPreference | None,
    saved: Mapping[str, str],
) -> str | None:
    selected = selected_api_key(provider, preference, saved)
    return selected.key if selected is not None and selected.source == "saved" else None


def activate_connections(
    preferences: Mapping[str, ConnectionPreference],
    endpoints: Mapping[str, EndpointConnection],
    store: APIKeyStore | None = None,
) -> None:
    """Serve the selected saved credentials and endpoints to subsequently built models.

    Environment credentials apply where nothing saved is selected. The process
    environment is never modified.

    Args:
        preferences: The connection selected for each provider.
        endpoints: The endpoint saved for each provider.
        store: The credential store holding saved keys and ChatGPT accounts.
    """
    store = store or APIKeyStore()
    saved = store.load()
    credentials: dict[str, ProviderCredentials] = {}
    for provider in PROVIDER_SPECS:
        api_key = _saved_api_key(provider, preferences.get(provider.id), saved)
        endpoint = endpoints.get(provider.id)
        base_url = endpoint.base_url if endpoint is not None and endpoint.source == "saved" else None
        if provider.id == "vllm" and base_url is not None:
            api_key = api_key or _UNAUTHENTICATED_VLLM_KEY
        if api_key is not None or base_url is not None:
            credentials[provider.id] = ProviderCredentials(api_key=api_key, base_url=base_url)
    set_provider_credentials(credentials)

    openai = preferences.get("openai")
    set_openai_codex_credentials(
        SavedChatGPTAccount(ChatGPTAccountStore(store.path), openai.credential_id)
        if isinstance(openai, ChatGPTPreference)
        else None
    )
