"""Owner-only local credential persistence for the interactive application."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from tabulaflow._paths import DEFAULT_HOME_DIR
from tabulaflow.agents.chatgpt import ChatGPTCredential
from tabulaflow.agents.runtime import invalidate_model_cache
from tabulaflow.app.config import APIKeyPreference, ConnectionPreference

CREDENTIALS_PATH = DEFAULT_HOME_DIR / "credentials.json"


def mask_api_key(key: str | None) -> str | None:
    """Return a masked API key suitable for display."""
    if key is None or len(key) < 12:
        return None
    return f"{key[:3]}***{key[-4:]}"


class InvalidCredentialStoreError(ValueError):
    """The credential store could not be parsed or validated."""


class _CredentialDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2] = 2
    api_keys: dict[str, str] = Field(default_factory=dict)
    chatgpt_accounts: dict[str, ChatGPTCredential] = Field(default_factory=dict)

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


def _chatgpt_connection_key(credential: ChatGPTCredential) -> tuple[str, str]:
    if credential.email and credential.email.strip():
        return credential.issuer, credential.email.strip().casefold()
    return credential.issuer, credential.subject


class ChatGPTCredentialStore:
    """Persist one ChatGPT connection per normalized email or subject."""

    def __init__(self, path: Path = CREDENTIALS_PATH) -> None:
        self.path = path
        self._file = _CredentialFile(path)

    def lock(self) -> FileLock:
        """Return the cross-process lock shared with token refresh."""
        return FileLock(f"{self.path}.chatgpt-refresh.lock")

    def list(self) -> tuple[ChatGPTCredential, ...]:
        """Return saved accounts in stable display order."""
        accounts = self._file.load().chatgpt_accounts.values()
        return tuple(sorted(accounts, key=lambda account: (account.display_label.casefold(), account.id)))

    def get(self, credential_id: str) -> ChatGPTCredential | None:
        """Return one account registration."""
        return self._file.load().chatgpt_accounts.get(credential_id)

    def save(self, credential: ChatGPTCredential) -> ChatGPTCredential:
        """Save one connection, replacing duplicates with the latest validated credentials."""
        with self._file.lock():
            document = self._file.load()
            duplicates = [
                account
                for account in document.chatgpt_accounts.values()
                if _chatgpt_connection_key(account) == _chatgpt_connection_key(credential)
            ]
            existing = next((account for account in duplicates if account.id == credential.id), None)
            if existing is None and duplicates:
                existing = duplicates[0]
            if existing is not None:
                credential = credential.model_copy(update={"id": existing.id})
            for account in duplicates:
                if account.id != credential.id:
                    del document.chatgpt_accounts[account.id]
            document.chatgpt_accounts[credential.id] = credential
            self._file.save(document)
            return credential

    def delete(self, credential_id: str) -> None:
        """Remove one account registration."""
        with self._file.lock():
            document = self._file.load()
            if credential_id in document.chatgpt_accounts:
                del document.chatgpt_accounts[credential_id]
                self._file.save(document)


def load_saved_api_keys(
    store: APIKeyStore | None = None,
    *,
    preferences: Mapping[str, ConnectionPreference] | None = None,
) -> dict[str, str]:
    """Load saved keys and return the original environment values for their names."""
    credentials = store or APIKeyStore()
    api_preferences = {
        provider: preference
        for provider, preference in (preferences or {}).items()
        if isinstance(preference, APIKeyPreference)
    }
    preferred_variables = {
        preference.variable for preference in api_preferences.values() if preference.source == "saved"
    }
    explicit_variables = {preference.variable for preference in api_preferences.values()}
    environment_variables: dict[str, str] = {}
    for name, key in credentials.load().items():
        environment_key = os.getenv(name, "")
        environment_variables[name] = environment_key
        if name in preferred_variables or (name not in explicit_variables and not environment_key.strip()):
            os.environ[name] = key
    return environment_variables


def activate_api_key(name: str, key: str, *, persist: bool = False, store: APIKeyStore | None = None) -> None:
    """Select an API key for new model clients and optionally persist it."""
    key = key.strip()
    if not key:
        raise ValueError("API key cannot be empty")
    if persist:
        (store or APIKeyStore()).save(name, key)
    os.environ[name] = key
    invalidate_model_cache()


def activate_vllm_connection(
    base_url: str,
    api_key: str,
    *,
    persist_key: bool = False,
    store: APIKeyStore | None = None,
) -> None:
    """Activate one vLLM endpoint and its optional authentication key."""
    if persist_key:
        credentials = store or APIKeyStore()
        if api_key:
            credentials.save("VLLM_API_KEY", api_key)
        else:
            credentials.delete("VLLM_API_KEY")
    os.environ["VLLM_BASE_URL"] = base_url
    if api_key:
        os.environ["VLLM_API_KEY"] = api_key
    else:
        os.environ.pop("VLLM_API_KEY", None)
    invalidate_model_cache()
