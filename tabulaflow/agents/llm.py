"""LLM model factory.

Every pydantic-ai ``Agent`` in tabulaflow is built through :func:`make_agent`,
so concurrency/RPM throttling and Claude-on-Vertex resolution apply *by
construction*. This replaces the global monkey-patches that used to live in
``patches.py`` (which hijacked ``pydantic_ai.models.infer_model`` and
``Model.request`` process-wide). Importing this module has no side effects.

Agents built through :func:`make_agent` lift pydantic-ai's default 50-request
cap so multi-step tool loops can continue.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, replace
from typing import Any, AsyncIterator, TypeVar, cast, overload

from aiolimiter import AsyncLimiter
from pydantic_ai import Agent, ToolOutput, UsageLimits
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models import Model, ModelRequestParameters, infer_model
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.profiles.anthropic import (
    ANTHROPIC_THINKING_BUDGET_MAP,
    anthropic_model_profile,
)
from pydantic_ai.providers import infer_provider_class
from pydantic_ai.settings import (
    ModelSettings,
    ServiceTier as ServiceTier,
    ThinkingEffort as ReasoningEffort,
    ThinkingLevel as ReasoningLevel,
)

from tabulaflow.agents.runtime import _get_agent_runtime, provider_credentials

__all__ = [
    "ReasoningEffort",
    "ReasoningLevel",
    "ServiceTier",
    "default_fanout_concurrency",
    "embedding_throttle",
    "keeps_agent_open",
    "make_agent",
    "make_model_settings",
    "model_api_key",
    "model_label",
    "uses_claude_agent",
    "uses_openai_responses",
]

_DEFAULT_USAGE_LIMITS = UsageLimits(request_limit=None)

_ANTHROPIC_ANSWER_TOKEN_HEADROOM = 8192

_OPENAI_RESPONSES_PROVIDERS = frozenset({"openai", "openai-responses", "openai-codex"})

# Model prefixes that select another API of a provider and share its credentials.
_CREDENTIAL_PROVIDERS = {"openai-chat": "openai", "openai-responses": "openai", "azure-responses": "azure"}


def uses_claude_agent(model: str) -> bool:
    return model.startswith("claude-agent:")


def keeps_agent_open(model: str) -> bool:
    """Whether a model owns conversational resources beyond a single run."""
    return uses_claude_agent(model)


def default_fanout_concurrency(model: str, *, fallback: int = 200) -> int:
    """Use fewer simultaneous workers when each conversation runs a local process."""
    return 2 if uses_claude_agent(model) else fallback


def model_api_key(model: object) -> str | None:
    """Resolve a model's API key, excluding subscription providers' placeholder keys."""
    if isinstance(model, str):
        model = _resolve_base(model)
    while isinstance(model, WrapperModel):
        model = model.wrapped
    if getattr(getattr(model, "provider", None), "name", None) in ("openai-codex", "claude-agent"):
        return None
    key = getattr(getattr(model, "client", None), "api_key", None)
    return key if isinstance(key, str) and key else None


def model_label(model: str) -> str:
    """Remove provider namespaces and a trailing release date from a model identifier.

    Examples:
        ``openai:gpt-5.6-sol`` becomes ``gpt-5.6-sol``.
        ``openai:gpt-5-2025-08-07`` becomes ``gpt-5``.
        ``anthropic:claude-sonnet-4-5-20250929`` becomes
        ``claude-sonnet-4-5``.
        ``fireworks:accounts/fireworks/models/kimi-k3`` becomes ``kimi-k3``.
    """
    _, separator, name = model.partition(":")
    label = (name if separator else model).rsplit("/", 1)[-1]
    return re.sub(r"-(?:\d{4}-\d{2}-\d{2}|\d{8})$", "", label)


def uses_openai_responses(model: str) -> bool:
    """Whether a model identifier selects Pydantic AI's OpenAI Responses model."""
    provider, _, _ = model.partition(":")
    if provider == "moonshotai":
        from tabulaflow.agents.kimi import is_kimi_code_endpoint

        return is_kimi_code_endpoint()
    return provider in _OPENAI_RESPONSES_PROVIDERS


def make_model_settings(
    *,
    model: str,
    reasoning: ReasoningLevel | None = None,
    service_tier: ServiceTier | None = None,
    timeout: float | None = None,
) -> ModelSettings:
    """Build pydantic-ai model settings from provider-neutral LLM config.

    Args:
        model: Provider-qualified model identifier (e.g. ``anthropic:claude-...``).
        reasoning: Unified thinking level, translated per provider.
        service_tier: Provider service tier, for providers that expose one.
        timeout: Request timeout in seconds, applied per read for Claude Code streams.
    """
    if service_tier is not None and model.startswith("moonshotai:"):
        from tabulaflow.agents.kimi import is_kimi_code_endpoint

        if is_kimi_code_endpoint():
            service_tier = None
    return cast(
        ModelSettings,
        {
            **_reasoning_model_settings(reasoning, model=model),
            **_anthropic_token_settings(reasoning, model=model),
            **_anthropic_cache_settings(model),
            **({} if service_tier is None else {"service_tier": service_tier}),
            **({} if timeout is None else {"timeout": timeout}),
        },
    )


def _reasoning_model_settings(reasoning: ReasoningLevel | None, *, model: str) -> ModelSettings:
    """Return provider-specific reasoning settings.

    ``pydantic-ai`` uses ``thinking`` as the provider-neutral reasoning knob.
    OpenAI Responses models get detailed reasoning summaries whenever thinking
    is enabled.
    """
    if reasoning is None:
        return ModelSettings()
    settings = ModelSettings(thinking=reasoning)
    if reasoning is not False and model.partition(":")[0] in _OPENAI_RESPONSES_PROVIDERS:
        settings = cast(ModelSettings, {**settings, "openai_reasoning_summary": "detailed"})
    return settings


def _anthropic_token_settings(reasoning: ReasoningLevel | None, *, model: str) -> ModelSettings:
    """Give budget-thinking Claude models enough output tokens for thinking and an answer."""
    if reasoning is None or reasoning is False:
        return ModelSettings()
    if model.startswith("anthropic:") or model.startswith("google-cloud:claude"):
        model_name = model.split(":", 1)[1]
    else:
        return ModelSettings()

    profile = anthropic_model_profile(model_name)
    if profile is not None and profile.get("anthropic_supports_adaptive_thinking", False):
        return ModelSettings()
    budget = ANTHROPIC_THINKING_BUDGET_MAP.get(cast(Any, reasoning))
    if budget is None:
        return ModelSettings()
    return ModelSettings(max_tokens=budget + _ANTHROPIC_ANSWER_TOKEN_HEADROOM)


def _anthropic_cache_settings(model: str) -> ModelSettings:
    if not (model.startswith("anthropic:") or model.startswith("google-cloud:claude")):
        return ModelSettings()
    return cast(
        ModelSettings,
        {
            "anthropic_cache": True,
            "anthropic_cache_instructions": True,
            "anthropic_cache_tool_definitions": True,
        },
    )


# ---------------------------------------------------------------------------
# Throttling — concurrency + requests-per-minute, with per-event-loop primitives
# owned by the process-wide agent runtime.
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _throttle(
    throttles: tuple[asyncio.Semaphore | None, AsyncLimiter | None],
) -> AsyncIterator[None]:
    sem, limiter = throttles
    async with AsyncExitStack() as stack:
        if sem is not None:
            await stack.enter_async_context(sem)
        if limiter is not None:
            await stack.enter_async_context(limiter)
        yield


@asynccontextmanager
async def embedding_throttle() -> AsyncIterator[None]:
    """Throttle an embedding call (concurrency + RPM from config)."""
    async with _throttle(_get_agent_runtime().embedding_throttles()):
        yield


class _TimedStream:
    """Bound each wait for an event, not the time the consumer spends processing it."""

    def __init__(self, stream: Any, timeout: float) -> None:
        self._stream = stream
        self._timeout = timeout

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)

    async def __aiter__(self) -> AsyncIterator[Any]:
        events = aiter(self._stream)
        while True:
            try:
                async with asyncio.timeout(self._timeout):
                    event = await anext(events)
            except StopAsyncIteration:
                return
            yield event


class _ClaudeAgentCompat(WrapperModel):
    """Enforce read timeouts and restore conversation IDs lost when Pydantic AI merges requests."""

    def _request_settings(self, settings: ModelSettings | None) -> tuple[ModelSettings | None, float | None]:
        timeout = settings.get("timeout") if settings else None
        if settings and isinstance(timeout, (int, float)):
            settings = settings.copy()
            del settings["timeout"]
            return settings, timeout
        return settings, None

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        settings, timeout = self._request_settings(model_settings)
        async with asyncio.timeout(timeout):
            return await self.wrapped.request(messages, settings, model_request_parameters)

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: Any | None = None,
    ) -> AsyncIterator[Any]:
        settings, timeout = self._request_settings(model_settings)
        conversation_id = getattr(run_context, "conversation_id", None)
        if conversation_id and messages and messages[-1].conversation_id is None:
            messages = [*messages[:-1], replace(messages[-1], conversation_id=conversation_id)]
        request = self.wrapped.request_stream(messages, settings, model_request_parameters, run_context)
        async with AsyncExitStack() as stack:
            async with asyncio.timeout(timeout):
                stream = await stack.enter_async_context(request)
            yield stream if timeout is None else _TimedStream(stream, timeout)


class _ThrottledModel(WrapperModel):
    """Gate every model request behind tabulaflow's concurrency + RPM limits."""

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        async with _throttle(_get_agent_runtime().llm_throttles()):
            return await self.wrapped.request(messages, model_settings, model_request_parameters)

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: Any | None = None,
    ) -> AsyncIterator[Any]:
        async with _throttle(_get_agent_runtime().llm_throttles()):
            async with self.wrapped.request_stream(
                messages, model_settings, model_request_parameters, run_context
            ) as stream:
                yield stream


# ---------------------------------------------------------------------------
# Base model resolution (incl. Claude on Google Vertex) + the public factory.
# ---------------------------------------------------------------------------


def _build_base(llm: str) -> Model:
    provider, _, model_name = llm.partition(":")
    if provider == "moonshotai":
        from tabulaflow.agents.kimi import build_kimi_code_model, is_kimi_code_endpoint

        if is_kimi_code_endpoint():
            return cast(Model, build_kimi_code_model(model_name))
    if provider == "openai-codex":
        credentials = _get_agent_runtime().openai_codex_credentials()
        if credentials is not None:
            from pydantic_ai.models.openai_codex import OpenAICodexModel
            from pydantic_ai.providers.openai_codex import OpenAICodexProvider

            return OpenAICodexModel(model_name, provider=OpenAICodexProvider(credential_source=credentials))
    if llm.startswith("google-cloud:claude"):
        import os

        from anthropic import AsyncAnthropicVertex
        from pydantic_ai.models.anthropic import AnthropicModel
        from pydantic_ai.providers.anthropic import AnthropicProvider

        return AnthropicModel(
            llm.split(":", 1)[1],
            provider=AnthropicProvider(
                anthropic_client=AsyncAnthropicVertex(
                    project_id=os.environ["GOOGLE_CLOUD_PROJECT"],
                    region=os.environ["GOOGLE_CLOUD_LOCATION"],
                )
            ),
        )
    explicit = provider_credentials().get(_CREDENTIAL_PROVIDERS.get(provider, provider))
    if explicit is None:
        return infer_model(llm)
    options = {name: value for name, value in asdict(explicit).items() if value is not None}
    return infer_model(llm, provider_factory=lambda name: infer_provider_class(name)(**options))


# Resolved base models are cached per event loop by the agent runtime. A
# base model owns its provider's ``httpx.AsyncClient`` (connection pool), so reusing
# it means every agent for the same model shares one client instead of leaking a
# fresh, never-closed one per ``make_agent`` call — which otherwise exhausts file
# descriptors under fan-out. Keyed by loop so a client is reused only within the
# loop it is bound to; the per-loop dict maps the model identifier to its base model.
def _resolve_base(llm: str | Model) -> Model:
    if isinstance(llm, Model):
        return llm
    if keeps_agent_open(llm):
        return _build_base(llm)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        # Resolved outside a running loop (e.g. sync agent construction): no loop
        # to key on, so build a fresh client and let it bind to its first caller's loop.
        return _build_base(llm)
    cache_key = llm
    if llm.partition(":")[0] == "moonshotai":
        from tabulaflow.agents.kimi import moonshotai_base_url

        cache_key = f"{llm}@{moonshotai_base_url()}"
    return _get_agent_runtime().get_base_model(cache_key, lambda: _build_base(llm))


def _make_model(llm: str | Model) -> Model:
    """Wrap a model identifier in tabulaflow's request throttling."""
    model = _resolve_base(llm)
    if model.system == "claude-agent":
        model = _ClaudeAgentCompat(model)
    return _ThrottledModel(model)


class _Agent(Agent):
    """``pydantic_ai.Agent`` configured for unlimited multi-step runs."""

    async def run(self, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("usage_limits") is None:
            kwargs["usage_limits"] = _DEFAULT_USAGE_LIMITS
        return await super().run(*args, **kwargs)

    def run_sync(self, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("usage_limits") is None:
            kwargs["usage_limits"] = _DEFAULT_USAGE_LIMITS
        return super().run_sync(*args, **kwargs)

    def run_stream(self, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("usage_limits") is None:
            kwargs["usage_limits"] = _DEFAULT_USAGE_LIMITS
        return super().run_stream(*args, **kwargs)

    def iter(self, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("usage_limits") is None:
            kwargs["usage_limits"] = _DEFAULT_USAGE_LIMITS
        return super().iter(*args, **kwargs)


_OutputT = TypeVar("_OutputT")


# The common, stable Agent(...) params are named for discoverability + type-checking;
# the long tail (capabilities, deps_type, builtin_tools, ...) flows through **kwargs.
# Deliberately NOT a verbatim copy of Agent.__init__ — that signature is large,
# overloaded, and version-volatile; **kwargs keeps make_agent forward-compatible.
@overload
def make_agent(
    model: str | Model,
    *,
    output_type: type[_OutputT],
    instructions: str | None = None,
    tools: Sequence[Any] = (),
    model_settings: Any = None,
    retries: int = 3,
    **kwargs: Any,
) -> Agent[object, _OutputT]: ...
@overload
def make_agent(
    model: str | Model,
    *,
    output_type: ToolOutput[_OutputT],
    instructions: str | None = None,
    tools: Sequence[Any] = (),
    model_settings: Any = None,
    retries: int = 3,
    **kwargs: Any,
) -> Agent[object, _OutputT]: ...
@overload
def make_agent(
    model: str | Model,
    *,
    instructions: str | None = None,
    tools: Sequence[Any] = (),
    model_settings: Any = None,
    retries: int = 3,
    **kwargs: Any,
) -> Agent[object, str]: ...
def make_agent(
    model: str | Model,
    *,
    output_type: Any = str,
    instructions: str | None = None,
    tools: Sequence[Any] = (),
    model_settings: Any = None,
    retries: int = 3,
    **kwargs: Any,
) -> Agent[Any, Any]:
    """Build a pydantic-ai Agent wired with tabulaflow's defaults.

    The model is wrapped with throttling and vertex-claude resolution, and runs
    default to no request limit. Every
    tabulaflow ``Agent`` should be built via this. The named params are the
    commonly-used ones (for discovery + type-checking); any other keyword accepted
    by :class:`pydantic_ai.Agent` (e.g. ``capabilities``, ``deps_type``) flows
    through ``**kwargs``.
    """
    return _Agent(
        _make_model(model),
        output_type=output_type,
        instructions=instructions,
        tools=tools,
        model_settings=model_settings,
        retries=retries,
        **kwargs,
    )
