"""Process-wide resources used by TabulaFlow agents."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypeVar, cast

from aiolimiter import AsyncLimiter

from tabulaflow.agents.config import AgentRuntimeConfig

if TYPE_CHECKING:
    from pydantic_ai.providers.openai_codex import OpenAICodexCredentialSource
    from tabulaflow.agents.tools.browser.manager import WebBrowserManager

_ModelT = TypeVar("_ModelT")
_ThrottlePair = tuple[asyncio.Semaphore | None, AsyncLimiter | None]


@dataclass(frozen=True)
class ProviderCredentials:
    """Settings passed to a Pydantic AI provider in place of its environment variables.

    Attributes:
        api_key: The provider's API key, or ``None`` to read its environment variable.
        base_url: The provider's endpoint, or ``None`` to read its environment variable.
    """

    api_key: str | None = None
    base_url: str | None = None


class _AgentRuntime:
    def __init__(self, config: AgentRuntimeConfig) -> None:
        self.config = config
        self._llm_throttles: dict[asyncio.AbstractEventLoop, _ThrottlePair] = {}
        self._embedding_throttles: dict[asyncio.AbstractEventLoop, _ThrottlePair] = {}
        self._base_models: dict[asyncio.AbstractEventLoop, dict[str, Any]] = {}
        self._browser_manager: WebBrowserManager | None = None
        self._openai_codex_credentials: OpenAICodexCredentialSource | None = None
        self._provider_credentials: Mapping[str, ProviderCredentials] = MappingProxyType({})
        self._resource_lock = threading.Lock()

    def llm_throttles(self) -> _ThrottlePair:
        return self._throttles(
            self._llm_throttles,
            self.config.max_llm_concurrency,
            self.config.max_llm_requests_per_minute,
        )

    def embedding_throttles(self) -> _ThrottlePair:
        return self._throttles(
            self._embedding_throttles,
            self.config.max_embedding_concurrency,
            self.config.max_embedding_requests_per_minute,
        )

    def set_llm_requests_per_minute(self, value: int | None) -> None:
        """Apply a new request rate to model calls started after this update."""
        if value is not None and value <= 0:
            raise ValueError("max_llm_requests_per_minute must be greater than 0 or None")
        with self._resource_lock:
            self.config = AgentRuntimeConfig(
                **{
                    **self.config.model_dump(),
                    "max_llm_requests_per_minute": value,
                }
            )
            self._llm_throttles.clear()

    def get_base_model(self, name: str, factory: Callable[[], _ModelT]) -> _ModelT:
        loop = asyncio.get_running_loop()
        per_loop = self._base_models.setdefault(loop, {})
        if name not in per_loop:
            per_loop[name] = factory()
        return cast(_ModelT, per_loop[name])

    def invalidate_base_models(self) -> None:
        """Ensure subsequently resolved models rebuild their provider credentials."""
        with self._resource_lock:
            self._base_models.clear()

    def set_openai_codex_credentials(self, source: OpenAICodexCredentialSource | None) -> None:
        """Select the credentials used by subsequently built ``openai-codex:`` models."""
        with self._resource_lock:
            self._openai_codex_credentials = source
            self._base_models.clear()

    def openai_codex_credentials(self) -> OpenAICodexCredentialSource | None:
        """Return the selected ``openai-codex:`` credentials, if any."""
        return self._openai_codex_credentials

    def set_provider_credentials(self, credentials: Mapping[str, ProviderCredentials]) -> None:
        """Select the provider settings used by subsequently built models."""
        with self._resource_lock:
            self._provider_credentials = MappingProxyType(dict(credentials))
            self._base_models.clear()

    def provider_credentials(self) -> Mapping[str, ProviderCredentials]:
        """Return the selected provider settings by provider name."""
        return self._provider_credentials

    def get_browser_manager(self) -> WebBrowserManager:
        if self._browser_manager is None:
            with self._resource_lock:
                if self._browser_manager is None:
                    from tabulaflow.agents.tools.browser.manager import WebBrowserManager

                    self._browser_manager = WebBrowserManager(
                        headless=self.config.browser_headless,
                        max_pages=self.config.browser_max_tabs,
                    )
        return self._browser_manager

    async def close(self) -> None:
        if self._browser_manager is not None:
            await self._browser_manager.close()
        self._llm_throttles.clear()
        self._embedding_throttles.clear()
        self._base_models.clear()
        self._browser_manager = None
        self._openai_codex_credentials = None
        self._provider_credentials = MappingProxyType({})

    @staticmethod
    def _throttles(
        cache: dict[asyncio.AbstractEventLoop, _ThrottlePair],
        max_concurrency: int | None,
        max_requests_per_minute: int | None,
    ) -> _ThrottlePair:
        loop = asyncio.get_running_loop()
        if loop not in cache:
            semaphore = asyncio.Semaphore(max_concurrency) if max_concurrency is not None else None
            limiter = AsyncLimiter(1, 60 / max_requests_per_minute) if max_requests_per_minute is not None else None
            cache[loop] = (semaphore, limiter)
        return cache[loop]


_runtime: _AgentRuntime | None = None
_runtime_lock = threading.Lock()


def initialize_agent_runtime(config: AgentRuntimeConfig) -> None:
    """Initialize the process-wide runtime before any agent capability uses it.

    Initialization is optional; otherwise defaults and environment values resolve
    lazily. A second initialization, including after lazy creation, raises
    ``RuntimeError``.

    Args:
        config: Fully resolved immutable runtime policy.
    """
    global _runtime
    with _runtime_lock:
        if _runtime is not None:
            raise RuntimeError("The agent runtime has already been initialized")
        _runtime = _AgentRuntime(config)


def set_llm_requests_per_minute(value: int | None) -> None:
    """Set the process-wide model request rate for subsequent requests.

    Hosts should apply changes while no model calls are active. Existing calls
    retain the throttle they acquired before the update.
    """
    _get_agent_runtime().set_llm_requests_per_minute(value)


def invalidate_model_cache() -> None:
    """Rebuild subsequently resolved models after provider credentials change."""
    _get_agent_runtime().invalidate_base_models()


def set_openai_codex_credentials(source: OpenAICodexCredentialSource | None) -> None:
    """Select the credential source for ``openai-codex:`` models.

    Without a source, ``openai-codex:`` models use Pydantic AI's default: the
    Codex CLI's ``auth.json``.

    Args:
        source: Application-owned credential storage, or ``None`` to restore the default.
    """
    _get_agent_runtime().set_openai_codex_credentials(source)


def set_provider_credentials(credentials: Mapping[str, ProviderCredentials]) -> None:
    """Select explicit settings for Pydantic AI providers, replacing earlier ones.

    Models built afterwards pass these settings to their provider. Providers
    without an entry read their environment variables, which this never modifies,
    so subprocesses such as shell commands do not inherit the settings.

    Args:
        credentials: Settings keyed by provider name, the model identifier prefix
            such as ``openai`` in ``openai:gpt-5.6-sol``.
    """
    _get_agent_runtime().set_provider_credentials(credentials)


def provider_credentials() -> Mapping[str, ProviderCredentials]:
    """Return the explicit provider settings by provider name."""
    return _get_agent_runtime().provider_credentials()


def _get_agent_runtime() -> _AgentRuntime:
    global _runtime
    if _runtime is None:
        with _runtime_lock:
            if _runtime is None:
                _runtime = _AgentRuntime(AgentRuntimeConfig())
    return _runtime


async def _reset_agent_runtime_for_tests() -> None:
    global _runtime
    with _runtime_lock:
        runtime = _runtime
        _runtime = None
    if runtime is not None:
        await runtime.close()


__all__ = [
    "ProviderCredentials",
    "initialize_agent_runtime",
    "invalidate_model_cache",
    "provider_credentials",
    "set_openai_codex_credentials",
    "set_provider_credentials",
    "set_llm_requests_per_minute",
]
