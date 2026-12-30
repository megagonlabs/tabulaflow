"""Persistent LLM configuration for the interactive application."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from typing import Annotated, Any, Literal, TypeAlias
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from tabulaflow._paths import DEFAULT_HOME_DIR
from tabulaflow.agents.llm import ReasoningLevel, default_fanout_concurrency, uses_claude_agent, uses_openai_responses

APP_CONFIG_PATH = str(DEFAULT_HOME_DIR / "app_config.json")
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


SUBAGENT_AUTO: Literal["auto"] = "auto"
_SUBAGENT_PARTNERS = {
    "openai:gpt-6.2-astra": "openai:gpt-6-luna",
    "openai:gpt-6.2-sol": "openai:gpt-6-luna",
    "openai:gpt-6-sol": "openai:gpt-6-luna",
    "openai:gpt-5.6-sol": "openai:gpt-5.6-luna",
    "anthropic:claude-fable-5-2": "anthropic:claude-sonnet-5-5",
    "anthropic:claude-opus-5-5": "anthropic:claude-sonnet-5-5",
    "deepseek:deepseek-v4-pro": "deepseek:deepseek-flash",
    "google:gemini-4-carbon": "google:gemini-4-hydrogen",
    "google:gemini-4-neon": "google:gemini-4-hydrogen",
    "openrouter:openai/gpt-6.2-astra": "openrouter:openai/gpt-6-luna",
    "openrouter:openai/gpt-6.2-sol": "openrouter:openai/gpt-6-luna",
}


def auto_subagent_model(main_model: str) -> str:
    """Return the lighter partner of a main model for subagent work, or the main model itself."""
    return _SUBAGENT_PARTNERS.get(main_model, main_model)


def _qualified_model(model: str) -> str:
    model = model.strip()
    if model == "test":
        return model
    provider, separator, name = model.partition(":")
    if not separator or not provider or not name:
        raise ValueError("Model must use the provider:model format")
    return model


class LLMRoleConfig(BaseModel):
    """Model settings for one agent role."""

    model_config = ConfigDict(validate_assignment=True, protected_namespaces=(), extra="forbid")

    model: str
    effort: ReasoningLevel = "medium"

    @field_validator("model")
    @classmethod
    def model_is_qualified(cls, model: str) -> str:
        """Require a provider-qualified model identifier."""
        return _qualified_model(model)


class SubagentConfig(LLMRoleConfig):
    """Subagent model settings, where model ``"auto"`` follows the main model."""

    model: str = SUBAGENT_AUTO
    concurrency: int | None = Field(default=None, ge=1, le=APP_MAX_FANOUT_CONCURRENCY)

    @field_validator("model")
    @classmethod
    def model_is_qualified(cls, model: str) -> str:
        """Require ``"auto"`` or a provider-qualified model identifier."""
        return SUBAGENT_AUTO if model.strip() == SUBAGENT_AUTO else _qualified_model(model)


class LLMConfig(BaseModel):
    """Atomic model and request-rate configuration for app agents."""

    model_config = ConfigDict(validate_assignment=True, protected_namespaces=(), extra="forbid")

    main: LLMRoleConfig
    subagent: SubagentConfig = Field(default_factory=SubagentConfig)
    requests_per_minute: LLMRequestsPerMinute = 300

    @property
    def subagent_model(self) -> str:
        """Return the subagent model, resolving ``"auto"`` from the main model."""
        if self.subagent.model == SUBAGENT_AUTO:
            return auto_subagent_model(self.main.model)
        return self.subagent.model

    @property
    def uses_claude_workers(self) -> bool:
        return uses_claude_agent(self.subagent_model)

    @property
    def request_limit(self) -> int | None:
        if self.uses_claude_workers and uses_claude_agent(self.main.model):
            return None
        return self.requests_per_minute

    @property
    def fanout_concurrency(self) -> int:
        if self.subagent.concurrency is not None:
            return self.subagent.concurrency
        return default_fanout_concurrency(
            self.subagent_model, fallback=fanout_concurrency_for_rpm(self.requests_per_minute)
        )

    def resolved(self, preferences: Mapping[str, ConnectionPreference]) -> LLMConfig:
        """Resolve the automatic subagent before routing both models through their connections."""
        config = self.model_copy(deep=True)
        config.main.model = runtime_model(self.main.model, preferences)
        config.subagent.model = runtime_model(self.subagent_model, preferences)
        return config


def fanout_concurrency_for_rpm(requests_per_minute: int) -> int:
    """Size app fan-out for ten seconds of request starts."""
    return min(APP_MAX_FANOUT_CONCURRENCY, (requests_per_minute + 5) // 6)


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


class ClaudeCodePreference(BaseModel):
    """Use Claude Code's current login, not a stored API credential."""

    model_config = ConfigDict(extra="forbid")
    source: Literal["claude-code"]


ConnectionPreference = Annotated[
    APIKeyPreference | ChatGPTPreference | ClaudeCodePreference, Field(discriminator="source")
]


def runtime_model(model: str, preferences: Mapping[str, ConnectionPreference]) -> str:
    """Return the Pydantic AI model identifier that serves an app model through its connection.

    Example:
        ``openai:gpt-5.6-sol`` with a ChatGPT account selected becomes
        ``openai-codex:gpt-5.6-sol``.
    """
    provider, _, name = model.partition(":")
    if provider == "openai" and isinstance(preferences.get("openai"), ChatGPTPreference):
        return f"openai-codex:{name}"
    if provider == "anthropic" and isinstance(preferences.get(provider), ClaudeCodePreference):
        return f"claude-agent:{name}"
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

    ``llm`` holds the model settings, ``None`` until the user connects a model.
    ``llm_enabled`` switches the model off without forgetting its settings; a
    user who explores data without ever connecting a model has neither.
    """

    model_config = ConfigDict(frozen=True, protected_namespaces=(), extra="forbid")

    llm: LLMConfig | None = None
    llm_enabled: bool = True
    connection_preferences: dict[str, ConnectionPreference] = Field(default_factory=dict)
    endpoint_connections: dict[str, EndpointConnection] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _read_llm_off(cls, data: Any) -> Any:
        """Read ``"llm": "off"``, saved before switching the model off kept its settings."""
        if isinstance(data, dict) and data.get("llm") == "off":
            return {**data, "llm": None, "llm_enabled": False}
        return data

    @property
    def llm_config(self) -> LLMConfig | None:
        """Return the models in use, or None when the model is off or not connected."""
        return self.llm if self.llm_enabled else None

    @property
    def requests_per_minute(self) -> int | None:
        """Return the configured request rate, including the app default."""
        config = self.runtime_config
        return config.request_limit if config is not None else 300

    @property
    def runtime_config(self) -> LLMConfig | None:
        """Return the configured models, with an automatic subagent resolved, routed through their connections."""
        return self.llm_config.resolved(self.connection_preferences) if self.llm_config else None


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
        item = error.errors(include_url=False, include_context=False, include_input=False)[0]
        location = ".".join(str(part) for part in item["loc"])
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
