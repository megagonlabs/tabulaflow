"""Persistent LLM configuration for the interactive application."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, TypeAlias
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from tabulaflow._paths import DEFAULT_HOME_DIR
from tabulaflow.agents.llm import ReasoningLevel, uses_openai_responses
from tabulaflow.agents.runtime import provider_credentials

APP_CONFIG_PATH = str(DEFAULT_HOME_DIR / "app_config.json")
LLM_OFF: Literal["off"] = "off"
LLMRequestsPerMinute: TypeAlias = Literal[300, 600, 1500, 3000, 6000]
LLM_REQUEST_RATE_OPTIONS: tuple[LLMRequestsPerMinute, ...] = (300, 600, 1500, 3000, 6000)
APP_MAX_LLM_CONCURRENCY = 1200
APP_MAX_FANOUT_CONCURRENCY = 1000


class InvalidAppConfigError(ValueError):
    """An app configuration file could not be parsed or validated."""


def normalize_endpoint_url(value: str) -> str:
    """Normalize and validate an HTTP endpoint URL."""
    value = value.strip()
    if not value:
        raise ValueError("Server URL cannot be empty")
    if "://" not in value:
        value = f"http://{value}"
    if any(character.isspace() for character in value):
        raise ValueError("Server URL cannot contain whitespace")
    try:
        url = urlsplit(value)
        _ = url.port
    except ValueError as error:
        raise ValueError("Enter a valid server URL") from error
    if url.scheme not in {"http", "https"} or not url.hostname or url.query or url.fragment:
        raise ValueError("Enter a valid HTTP server URL")
    if url.username or url.password:
        raise ValueError("Server URL cannot contain credentials")
    return value.rstrip("/")


def model_supports_apply_patch(model: str) -> bool:
    """Whether the app should expose the GPT-trained patch tool."""
    provider, _, model_name = model.partition(":")
    if provider == "moonshotai" or not uses_openai_responses(model):
        return False
    version_match = re.match(r"^gpt-(\d+)(?:[.-]|$)", model_name)
    return version_match is not None and int(version_match.group(1)) >= 5


class LLMRoleConfig(BaseModel):
    """Model settings for one agent role."""

    model_config = ConfigDict(validate_assignment=True, protected_namespaces=(), extra="forbid")

    model: str
    effort: ReasoningLevel = "medium"

    @field_validator("model")
    @classmethod
    def model_is_qualified(cls, model: str) -> str:
        """Require a provider-qualified model identifier."""
        model = model.strip()
        if model == "test":
            return model
        provider, separator, name = model.partition(":")
        if not separator or not provider or not name:
            raise ValueError("Model must use the provider:model format")
        return model


class LLMConfig(BaseModel):
    """Atomic model and request-rate configuration for app agents."""

    model_config = ConfigDict(validate_assignment=True, protected_namespaces=(), extra="forbid")

    main: LLMRoleConfig
    subagent: LLMRoleConfig
    requests_per_minute: LLMRequestsPerMinute = 300


def fanout_concurrency_for_rpm(requests_per_minute: int) -> int:
    """Size app fan-out for ten seconds of request starts."""
    return min(APP_MAX_FANOUT_CONCURRENCY, (requests_per_minute + 5) // 6)


OPENAI_DEFAULT_LLM_CONFIG = LLMConfig(
    main=LLMRoleConfig(model="openai:gpt-5.6-sol", effort="medium"),
    subagent=LLMRoleConfig(model="openai:gpt-5.6-luna", effort="medium"),
)
ANTHROPIC_DEFAULT_LLM_CONFIG = LLMConfig(
    main=LLMRoleConfig(model="anthropic:claude-opus-5-5", effort="high"),
    subagent=LLMRoleConfig(model="anthropic:claude-sonnet-5", effort="medium"),
)

class APIKeyPreference(BaseModel):
    """An API-key source explicitly selected in the app."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["environment", "saved"]
    variable: str = Field(min_length=1)


class ChatGPTPreference(BaseModel):
    """A saved ChatGPT account selected for OpenAI models."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["chatgpt"]
    credential_id: str = Field(min_length=1)


ConnectionPreference = Annotated[APIKeyPreference | ChatGPTPreference, Field(discriminator="source")]


def runtime_model(model: str, preferences: Mapping[str, ConnectionPreference]) -> str:
    """Return the Pydantic AI model identifier that serves an app model through its connection.

    Example:
        ``openai:gpt-5.6-sol`` with a ChatGPT subscription selected becomes
        ``openai-codex:gpt-5.6-sol``.
    """
    provider, _, name = model.partition(":")
    if provider == "openai" and isinstance(preferences.get("openai"), ChatGPTPreference):
        return f"openai-codex:{name}"
    return model


class EndpointConnection(BaseModel):
    """A saved endpoint and the source selected for runtime use."""

    model_config = ConfigDict(extra="forbid")

    base_url: str
    source: Literal["environment", "saved"] = "saved"

    @field_validator("base_url")
    @classmethod
    def valid_base_url(cls, base_url: str) -> str:
        """Require a normalized HTTP endpoint URL."""
        return normalize_endpoint_url(base_url)


class AppConfig(BaseModel):
    """Durable interactive-app preferences.

    ``None`` chooses defaults from detected credentials, ``"off"`` explicitly
    disables the LLM, and an :class:`LLMConfig` is an explicit configuration.
    """

    model_config = ConfigDict(validate_assignment=True, protected_namespaces=(), extra="forbid")

    llm: LLMConfig | Literal["off"] | None = None
    connection_preferences: dict[str, ConnectionPreference] = Field(default_factory=dict)
    endpoint_connections: dict[str, EndpointConnection] = Field(default_factory=dict)


@dataclass(frozen=True)
class ResolvedLLMConfig:
    """Persisted LLM and connection intent paired with its effective runtime configuration."""

    selection: LLMConfig | Literal["off"] | None
    config: LLMConfig | None
    automatic_env: str | None = None
    connection_preferences: dict[str, ConnectionPreference] = field(default_factory=dict)
    endpoint_connections: dict[str, EndpointConnection] = field(default_factory=dict)

    @property
    def requests_per_minute(self) -> LLMRequestsPerMinute:
        """Return the active request rate, including the app default."""
        return self.config.requests_per_minute if self.config is not None else 300

    @property
    def runtime_config(self) -> LLMConfig | None:
        """Return the effective configuration with models routed through their connections."""
        if self.config is None:
            return None
        config = self.config.model_copy(deep=True)
        for role in (config.main, config.subagent):
            role.model = runtime_model(role.model, self.connection_preferences)
        return config

    def __post_init__(self) -> None:
        if self.selection is not None and self.selection != LLM_OFF and not isinstance(self.selection, LLMConfig):
            raise ValueError("LLM selection must be automatic, off, or an LLM configuration")
        if self.selection == LLM_OFF and self.config is not None:
            raise ValueError("LLM off cannot resolve to a configuration")
        if isinstance(self.selection, LLMConfig) and self.selection != self.config:
            raise ValueError("An explicit LLM selection must be its effective configuration")
        if self.automatic_env is not None and (self.selection is not None or self.config is None):
            raise ValueError("Detected environment settings are only valid for automatic configuration")


def has_api_key(provider: str, variable: str) -> bool:
    """Whether models of a provider have an API key, saved or from the environment."""
    credentials = provider_credentials().get(provider)
    return bool(credentials is not None and credentials.api_key) or bool(os.getenv(variable, "").strip())


def resolve_llm_config(config: AppConfig) -> ResolvedLLMConfig:
    """Resolve persisted intent into the effective runtime configuration."""
    preferences = config.connection_preferences

    def resolved(
        selection: LLMConfig | Literal["off"] | None,
        llm_config: LLMConfig | None,
        automatic_env: str | None = None,
    ) -> ResolvedLLMConfig:
        return ResolvedLLMConfig(
            selection,
            llm_config,
            automatic_env,
            connection_preferences=preferences,
            endpoint_connections=config.endpoint_connections,
        )

    if config.llm == LLM_OFF:
        return resolved(LLM_OFF, None)
    if isinstance(config.llm, LLMConfig):
        return resolved(config.llm, config.llm)
    if isinstance(preferences.get("openai"), ChatGPTPreference):
        return resolved(None, OPENAI_DEFAULT_LLM_CONFIG)
    if has_api_key("openai", "OPENAI_API_KEY"):
        return resolved(None, OPENAI_DEFAULT_LLM_CONFIG, "OPENAI_API_KEY")
    if has_api_key("anthropic", "ANTHROPIC_API_KEY"):
        return resolved(None, ANTHROPIC_DEFAULT_LLM_CONFIG, "ANTHROPIC_API_KEY")
    return resolved(None, None)


def load_app_config(path: str = APP_CONFIG_PATH) -> AppConfig:
    """Load app configuration, returning defaults when the file is absent."""
    if not os.path.exists(path):
        return AppConfig()
    try:
        with open(path) as f:
            return AppConfig.model_validate(json.load(f))
    except json.JSONDecodeError as error:
        detail = f"Invalid JSON at line {error.lineno}, column {error.colno}."
        raise InvalidAppConfigError(_invalid_app_config_message(path, detail)) from error
    except ValidationError as error:
        errors = error.errors(include_url=False, include_context=False, include_input=False)
        relevant = [item for item in errors if "literal['off']" not in item["loc"]]
        item = (relevant or errors)[0]
        location = ".".join(str(part) for part in item["loc"] if part != "LLMConfig")
        detail = f"{location}: {item['msg']}."
        raise InvalidAppConfigError(_invalid_app_config_message(path, detail)) from error


def _invalid_app_config_message(path: str, detail: str) -> str:
    display_path = path.replace(os.path.expanduser("~"), "~", 1)
    return f"Invalid app configuration: {display_path}\n{detail} Fix or delete the file."


def save_app_config(config: AppConfig, path: str = APP_CONFIG_PATH) -> None:
    """Atomically persist deliberately set app configuration fields."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(config.model_dump(mode="json", exclude_unset=True), f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def update_app_config(path: str = APP_CONFIG_PATH, **prefs: Any) -> None:
    """Load, update, validate, and save app preferences."""
    config = load_app_config(path)
    data = config.model_dump(mode="python")
    data.update(prefs)
    save_app_config(AppConfig.model_validate(data), path)
